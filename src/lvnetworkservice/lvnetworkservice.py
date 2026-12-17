# -*- coding: utf-8 -*-
from datetime import datetime
from pathlib import Path
import time
from typing import List
from esdl import esdl
import helics as h
from dots_infrastructure.DataClasses import EsdlId, HelicsCalculationInformation, SubscriptionDescription, TimeStepInformation
from dots_infrastructure.HelicsFederateHelpers import HelicsSimulationExecutor
from dots_infrastructure.Logger import LOGGER
from esdl import EnergySystem
import networkx as nx
import dss
import math
from dataclasses import dataclass, field
import re

# Voltage band (p.u.) within which every load stays constant power (Model=1). Outside it OpenDSS
# turns the load into a constant impedance. The OpenDSS defaults (0.95 / 1.05) are too narrow for
# LV feeders; these are the values of the old-lv-service branch. Set per load, not globally.
LOAD_VOLTAGE_LIMITS = "Vminpu=0.60 Vmaxpu=1.50"

# Number of decimals of the per-phase output fields.
OUTPUT_DECIMALS = 3

# Connection buses with a voltage below this value [V] are reported as "no voltage".
NO_VOLTAGE_THRESHOLD_V = 1.0

@dataclass
class DssCircuitProperties:
    primary_trafo_busses : List[str]
    primary_voltage_bases : List[float]
    secondary_trafo_busses : List[str]
    secondary_voltage_bases: List[float]

@dataclass
class PowerFlowResult:
    bus_voltage_mag : List[float]
    total_line_current_mag : List[float]
    transformer_power : List[float]
    total_line_current_lim : List[float]
    transformer_power_lim : List[float]
    # Per line: [I1, I2, I3] or [I1, I2, I3, IN] in A, terminal 1.
    line_phase_currents : List[List[float]] = field(default_factory=list)
    # Per transformer: [P1, P2, P3, Q1, Q2, Q3] secondary side, kW / kvar, positive towards the homes.
    transformer_phase_powers : List[List[float]] = field(default_factory=list)
    # Per connection bus: {phase: |V_phase - V_neutral|} in V, only phases the home has.
    connection_phase_neutral_voltages : dict = field(default_factory=dict)
    converged : bool = True

class CalculationServiceLVNetwork(HelicsSimulationExecutor):

    def __init__(self):
        super().__init__()

        subscriptions_values = [
            SubscriptionDescription(esdl_type="EConnection",
                                    input_name="aggregated_active_power",
                                    input_unit="W", 
                                    input_type=h.HelicsDataType.VECTOR),
            SubscriptionDescription(esdl_type="EConnection",
                                    input_name="aggregated_reactive_power",
                                    input_unit="VAr",
                                    input_type=h.HelicsDataType.VECTOR)
        ]

        e_connection_period_in_seconds = 900

        calculation_information = HelicsCalculationInformation(
            time_period_in_seconds=e_connection_period_in_seconds,
            offset=0, 
            uninterruptible=False, 
            wait_for_current_time_update=False, 
            terminate_on_error=True, 
            calculation_name="load_flow_current_step",
            inputs=subscriptions_values,
            outputs=[],
            calculation_function=self.load_flow_current_step
        )
        self.dss_engine = dss.DSS
        self.lines_section_start_marker = '! Lines \n'
        self.transformer_section_start_marker = '! Trafo \n'
        self.load_definition_section_start_marker = '! Load Definitions \n'
        self.add_calculation(calculation_information)
        self.ems_list : dict[str, List[str]] = {}
        self.all_node_names : List[str] = []
        self.all_line_names : List[str] = []
        self.all_transformer_names : List[str] = []
        self.node_index : dict[str, int] = {}
        # Lower-case connection bus name -> phases the home has (1, 2 and/or 3).
        self.connection_bus_phases : dict[str, List[int]] = {}
        # Lower-case names of lines whose line code has no Normamps (no `_limit` field is written).
        self.unrated_line_names : set[str] = set()
        self.line_code_file_name = "LineCode.dss"
        self.checked_connection_voltages = False
        self.dss_file_name = "main.dss"

    def get_assets_of_type(self, assets : List[esdl.Asset], type):
        return [a for a in assets if isinstance(a, type)]

    def init_calculation_service(self, energy_system : esdl.EnergySystem):
        assets = energy_system.instance[0].area.asset
        self.network_name = energy_system.name.replace(" ", '_')
        lines_to_write = []
        dss_circuit_properties = self.build_base_dss_file(assets, lines_to_write)
        self.add_mv_network_to_main_dss(assets, lines_to_write)
        self.add_lv_networks_to_main_dss(assets, dss_circuit_properties)
        LOGGER.debug('OpenDSS compile network')
        self.dss_engine.Text.Command = f"compile {self.dss_file_name}"   
        self.all_node_names = self.dss_engine.ActiveCircuit.AllNodeNames
        self.all_line_names = self.dss_engine.ActiveCircuit.Lines.AllNames
        self.all_transformer_names = self.dss_engine.ActiveCircuit.Transformers.AllNames
        self.node_index = {name : i for i, name in enumerate(self.all_node_names)}
        self.unrated_line_names = self.find_unrated_lines()
        self.checked_connection_voltages = False

    def read_line_codes_without_normamps(self) -> set[str]:
        """Return the lower-case names of the line codes in the line code file that do not set Normamps.
        OpenDSS then uses its default rating, which is not a real cable rating."""
        line_code_path = Path(self.line_code_file_name)
        if not line_code_path.exists():
            LOGGER.warning(f"Line code file {line_code_path} not found; all lines get a _limit field")
            return set()
        definitions : dict[str, str] = {}
        current_code = None
        with open(line_code_path, "r") as f:
            for line in f:
                stripped = line.strip()
                match = re.match(r"new\s+linecode\.(\S+)", stripped, re.IGNORECASE)
                if match:
                    current_code = match.group(1).lower()
                    definitions[current_code] = stripped
                elif stripped.startswith("~") and current_code is not None:
                    definitions[current_code] += " " + stripped
                elif stripped:
                    current_code = None
        return {code for code, definition in definitions.items() if "normamps" not in definition.lower()}

    def find_unrated_lines(self) -> set[str]:
        codes_without_rating = self.read_line_codes_without_normamps()
        unrated_lines = set()
        lines = self.dss_engine.ActiveCircuit.Lines
        if len(codes_without_rating) > 0 and lines.Count > 0:
            index = lines.First
            while index > 0:
                if lines.LineCode.lower() in codes_without_rating:
                    unrated_lines.add(lines.Name.lower())
                index = lines.Next
        if len(unrated_lines) > 0:
            LOGGER.info(f"No _limit field for {len(unrated_lines)} lines without a rating in their line code: {sorted(unrated_lines)}")
        return unrated_lines

    def generate_dss_electricity_cable(self, cable : esdl.ElectricityCable, bus_from : esdl.Joint, bus_to : esdl.Joint, include_ground = True):
        phases_specifications = '.1.2.3.4' if include_ground else '.1.2.3'
        phases = 4 if include_ground else 3
        dss_cable = 'New Line.' + cable.name + f' Phases={phases} Bus1=' + bus_from.name.split('Bus')[
                        0] + phases_specifications + ' Bus2=' + bus_to.name.split('Bus')[
                                     0] + phases_specifications + ' LineCode=' + cable.assetType + ' Length=' + str(
                        cable.length) + ' Units=m \n'
        return dss_cable

    def add_mv_network_to_main_dss(self, assets : List[esdl.Asset], lines_to_write : List[str]) -> DssCircuitProperties:

        self.add_mv_lines(assets, lines_to_write)

        with open(self.dss_file_name, "w") as f:
            f.writelines(lines_to_write)

        lines_to_write.clear()

        self.dss_engine.Text.Command = f"compile {self.dss_file_name}"

        self.cut_cable_in_mv_network(self.dss_file_name)
    
    def build_base_dss_file(self, assets : List[esdl.Asset], lines_to_write : List[str]) -> DssCircuitProperties:
        lines_to_write.append('Clear \n')
        lines_to_write.append('\nSet DefaultBaseFrequency=50 \n')

        self.generate_source(assets, lines_to_write)
        dss_circuit_properties = self.generate_trafos(assets, lines_to_write)

        return dss_circuit_properties

    def add_mv_lines(self, assets : List[esdl.Asset], lines_to_write : List[str]) -> DssCircuitProperties:
        lines_to_write.append('\n! LineCodes \n')
        lines_to_write.append('Redirect LineCode.dss \n')
        lines_to_write.append('\n')
        lines_to_write.append(self.lines_section_start_marker)

        for a in self.get_assets_of_type(assets, esdl.ElectricityCable):
            if "mv_cable" in a.name.lower():
                for port in a.port:
                    if isinstance(port, esdl.InPort):
                        bus_from = port.connectedTo[0].energyasset
                    else:
                        bus_to = port.connectedTo[0].energyasset
                dss_cable = self.generate_dss_electricity_cable(a, bus_from, bus_to, False)
                lines_to_write.append(dss_cable)


    def remove_cable_from_dss_file(self, joint_name1 : str, joint_name2 : str, file_name : str):
        with open(file_name, "r") as file:
            lines = file.readlines()

        line_sub_string_opt1 = f"Bus1={joint_name1} Bus2={joint_name2}"
        line_sub_string_opt2 = f"Bus1={joint_name2} Bus2={joint_name1}"
        found_line = next(line for line in lines if line_sub_string_opt1 in line or line_sub_string_opt2 in line)
        LOGGER.info(f"Removing line: {found_line}")
        lines.remove(found_line)

        with open(self.dss_file_name, "w") as file:
            file.writelines(lines)

    def cut_cable_in_mv_network(self, file_name : str):
        graph = self.build_mv_network_graph()

        if len(graph.nodes) > 0:
            source_bus = "jointhighvoltagetrafo.1.2.3"

            impedance_distances = nx.single_source_dijkstra_path_length(graph, source_bus, weight="weight")
            joint_max_impedence_distance = max(impedance_distances, key = impedance_distances.get)
    
            edges_max_distance = graph.edges([joint_max_impedence_distance])
            max_impedence_distance = 0
            to_node_with_max_distance = None
            for edge in edges_max_distance:
                to_node = edge[1] if edge[0] == joint_max_impedence_distance else edge[0]
                impedence_distance = impedance_distances[to_node]
                if impedence_distance > max_impedence_distance:
                    max_impedence_distance = impedence_distance
                    to_node_with_max_distance = to_node
            cable_to_remove = (joint_max_impedence_distance, to_node_with_max_distance)
            self.remove_cable_from_dss_file(cable_to_remove[0], cable_to_remove[1], file_name)

    def build_mv_network_graph(self) -> nx.Graph:
        graph = nx.Graph()
        if self.dss_engine.ActiveCircuit.Lines.AllNames != ['NONE']:
            self.dss_engine.ActiveCircuit.SetActiveElement(f"Line.{self.dss_engine.ActiveCircuit.Lines.AllNames[0]}")
            property_mapping = {
                "Bus1" : "",
                "Bus2" : "",
                "R1" : 0,
                "X1" : 0,
                "Length" : 0
            }
            for i, prop_name in enumerate(self.dss_engine.ActiveCircuit.ActiveCktElement.AllPropertyNames):
                if prop_name in property_mapping:
                    property_mapping[prop_name] = i

            for l in range(len(self.dss_engine.ActiveCircuit.Lines.AllNames)):
                LOGGER.info(f"Setting active element: {'Line.{0}'.format(self.dss_engine.ActiveCircuit.Lines.AllNames[l])}")
    
                self.dss_engine.ActiveCircuit.SetActiveElement(
                    'Line.{0}'.format(self.dss_engine.ActiveCircuit.Lines.AllNames[l]))
                active_ckt_element = self.dss_engine.ActiveCircuit.ActiveCktElement
    
                property_values = {}
                for key, index in property_mapping.items():
                    property_values[key] = active_ckt_element.Properties[index].Val
                bus1 = active_ckt_element.BusNames[0]
                bus2 = active_ckt_element.BusNames[1]
                LOGGER.info(f"Processing line between bus {bus1} and bus {bus2} with length {property_values["Length"]}")
                length = float(property_values["Length"])
                r1 = float(property_values["R1"]) * length
                x1 = float(property_values["X1"]) * length
                LOGGER.info(f"Line R1 value: {r1}, Line X1 value {x1}")
                impedance = (r1**2 + x1**2)**0.5
                graph.add_edge(bus1, bus2, weight=impedance)
                LOGGER.info(f"Added edge {bus1} - {bus2} with impedance {impedance}")

            assert len(graph.edges) == len(self.dss_engine.ActiveCircuit.Lines.AllNames)
        return graph

    def add_lv_networks_to_main_dss(self, assets : List[esdl.Asset], dss_circuit_properties : DssCircuitProperties):
        lines = []
        with open(Path(self.dss_file_name), "r") as f:
            lines = f.readlines()

        new_lines_descriptions = []

        self.add_lv_lines_to_network(assets, dss_circuit_properties, new_lines_descriptions)

        lines_index_start = lines.index(self.lines_section_start_marker)
        lines = lines[:lines_index_start+1] + new_lines_descriptions + lines[lines_index_start+1:]

        lines.append('\n')
        lines.append(self.load_definition_section_start_marker)
        self.add_loads_to_network(assets, lines)

        all_voltage_bases = set(dss_circuit_properties.primary_voltage_bases).union(set(dss_circuit_properties.secondary_voltage_bases))
        all_voltage_bases = sorted(all_voltage_bases, reverse=True)
        lines.append('\n! Final Configurations \n')
        lines.append(f"Set VoltageBases = {all_voltage_bases} \n") 
        lines.append("CalcVoltageBases \n") 
        for i, voltage_base in enumerate(dss_circuit_properties.primary_voltage_bases):
            lines.append(f'SetkVBase Bus={dss_circuit_properties.primary_trafo_busses[i]} kVLL={voltage_base}\n')
        for i, voltage_base in enumerate(dss_circuit_properties.secondary_voltage_bases):
            lines.append(f'SetkVBase Bus={dss_circuit_properties.secondary_trafo_busses[i]} kVLL={voltage_base}\n')

        # lines.append('CalcVoltageBases\n')

        lines.append('\n! Solve\n')

        lines.append('Set mode=snapshot\n')
        lines.append('! Solve\n')

        with open(self.dss_file_name, "w") as f:
            f.writelines(lines)

    def add_lv_lines_to_network(self, assets, dss_circuit_properties, new_lines_descriptions):
        for a in self.get_assets_of_type(assets, esdl.ElectricityCable):
            if "mv_cable" not in a.name.lower():
                for port in a.port:
                    if isinstance(port, esdl.InPort):
                        busFrom = port.connectedTo[0].energyasset
                    else:
                        busTo = port.connectedTo[0].energyasset
                length = a.length
                linecode = a.assetType
                if busFrom.name.split('Bus')[0] in dss_circuit_properties.secondary_trafo_busses:
                    new_lines_descriptions.append('New Line.' + a.name + ' Phases=4 Bus1=' + busFrom.name.split('Bus')[
                        0] + '.1.2.3.0' + ' Bus2=' + busTo.name.split('Bus')[
                                     0] + '.1.2.3.4 LineCode=' + linecode + ' Length=' + str(
                        length) + ' Units=m \n')
                else:
                    new_lines_descriptions.append('New Line.' + a.name + ' Phases=4 Bus1=' + busFrom.name.split('Bus')[
                        0] + '.1.2.3.4' + ' Bus2=' + busTo.name.split('Bus')[
                                     0] + '.1.2.3.4 LineCode=' + linecode + ' Length=' + str(
                        length) + ' Units=m \n')

    def add_loads_to_network(self, assets, lines):
        for a in self.get_assets_of_type(assets, esdl.Building):
            name = ""
            e_connection = self.get_assets_of_type(a.asset, esdl.EConnection)[0]
            self.ems_list[e_connection.id] = []
            name = e_connection.name
            self.connection_bus_phases[name.lower()] = self.get_phases_of_building(a)
            for electricity_demand in self.get_assets_of_type(a.asset, esdl.ElectricityDemand):
                # van 10 kv naar 0.4 kv basen
                lines.append(
                    'New Load.{name}_Ph1 Bus1={bus}.1.4 Phases=1 Conn=wye Model=1 kV=0.23 kW=1 kvar=0.0 {limits} \n'.format(
                        name=name, bus=name, limits=LOAD_VOLTAGE_LIMITS))
                lines.append(
                    'New Load.{name}_Ph2 Bus1={bus}.2.4 Phases=1 Conn=wye Model=1 kV=0.23 kW=1 kvar=0.0 {limits} \n'.format(
                        name=name, bus=name, limits=LOAD_VOLTAGE_LIMITS))
                lines.append(
                    'New Load.{name}_Ph3 Bus1={bus}.3.4 Phases=1 Conn=wye Model=1 kV=0.23 kW=1 kvar=0.0 {limits} \n'.format(
                        name=name, bus=name, limits=LOAD_VOLTAGE_LIMITS))
                self.ems_list[e_connection.id].append(f"Load.{name}_Ph1")
                self.ems_list[e_connection.id].append(f"Load.{name}_Ph2")
                self.ems_list[e_connection.id].append(f"Load.{name}_Ph3")

    def get_phases_of_building(self, building : esdl.Building) -> List[int]:
        """Phases a home really has: the last character of the names of its ElectricityNetworks.
        Falls back to all three phases when no network name ends in 1, 2 or 3."""
        phases = set()
        for network in self.get_assets_of_type(building.asset, esdl.ElectricityNetwork):
            if network.name and network.name[-1] in "123":
                phases.add(int(network.name[-1]))
        if len(phases) == 0:
            LOGGER.warning(f"Building {building.name}: no phase found in the names of its ElectricityNetworks, assuming phases 1, 2 and 3")
            return [1, 2, 3]
        return sorted(phases)

    def generate_trafos(self, assets : List[esdl.Asset], lines_to_write : List[str]) -> DssCircuitProperties:
        lines_to_write.append('\n! Trafo XFMRCodes \n')
        lines_to_write.append('Redirect XFMRCode.dss \n')
        lines_to_write.append('\n')
        lines_to_write.append(self.transformer_section_start_marker)
        dss_circuit_properties = DssCircuitProperties([], [], [], [])

        for a in self.get_assets_of_type(assets, esdl.Transformer):
            for port in a.port:
                if isinstance(port, esdl.InPort):
                    busFrom = port.connectedTo[0].energyasset
                    dss_circuit_properties.primary_voltage_bases.append(a.voltagePrimary)
                    dss_circuit_properties.primary_trafo_busses.append(busFrom.name.split('Bus')[0])
                else:
                    busTo = port.connectedTo[0].energyasset
                    dss_circuit_properties.secondary_voltage_bases.append(a.voltageSecundary)
                    dss_circuit_properties.secondary_trafo_busses.append(busTo.name.split('Bus')[0])
            lines_to_write.append(
                'New Transformer.{name} Xfmrcode={type} Buses=[{bus1}  {bus2}.1.2.3] kVs=[{Uprim} {Usecund}] \n'.format(
                    name=a.name, type=a.assetType, bus1=busFrom.name.split('Bus')[0],
                    bus2=busTo.name.split('Bus')[0], Uprim=a.voltagePrimary, Usecund=a.voltageSecundary))
        return dss_circuit_properties

    def generate_source(self, assets : List[esdl.Asset], lines_to_write : List[str]) -> DssCircuitProperties:
        LOGGER.debug(self.network_name)
        lines_to_write.append('\n! Swing or Source Bar \n')

        import_count = 0

        for a in self.get_assets_of_type(assets, esdl.Import):
            import_count += 1
            for port in a.port:
                busTo = port.connectedTo[0].energyasset
            if import_count == 1:
                lines_to_write.append(
                    'New circuit.{network} phases=3 pu=1.0 basekv={Uref} bus1={bus1} \n'.format(
                        network='{0}_{1}'.format(self.network_name,import_count),
                        Uref=a.assetType, bus1=
                        busTo.name.split('Bus')[
                            0]))
            else:
                lines_to_write.append(
                    'New Vsource.{network} phases=3 pu=1.0 basekv={Uref} bus1={bus1} \n'.format(
                        network='{0}_{1}'.format(self.network_name, import_count),
                        Uref=a.assetType, bus1=
                        busTo.name.split('Bus')[
                            0]))


    def load_flow_current_step(self, param_dict : dict, simulation_time : datetime, time_step_number : TimeStepInformation, esdl_id : EsdlId, energy_system : EnergySystem):
        
        self.set_load_flow_parameters(param_dict)

        converged = self.do_load_flow(simulation_time)

        start = time.time()
        results = self.process_results()
        results.converged = converged
        if not self.checked_connection_voltages:
            self.warn_about_connections_without_voltage()
            self.checked_connection_voltages = True
        end = time.time()
        LOGGER.info(f"Processing results took {end - start} seconds")
        start = time.time()
        self.write_results_to_influx(esdl_id, simulation_time, results)
        end = time.time()
        LOGGER.info(f"Writing results took {end - start} seconds")

        return {}


    def set_load_flow_parameters(self, param_dict : dict):
        # START user calc
        LOGGER.info("calculation 'load_flow_current_step' started")     

        LOGGER.debug('OpenDSS add loads to network')

        self.dss_engine.ActiveCircuit.SetActiveElement(f"{self.ems_list[list(self.ems_list.keys())[0]][0]}")
        property_mapping : dict [str, int] = {
            "kW" : 0,
            "kvar" : 0
        }
        for i, prop_name in enumerate(self.dss_engine.ActiveCircuit.ActiveCktElement.AllPropertyNames):
            if prop_name in property_mapping:
                property_mapping[prop_name] = i
        for id in self.ems_list:
            num_phases = len(param_dict[f'EConnection/aggregated_active_power/{id}'])
            for i, name in enumerate(self.ems_list[id]):
                if i < num_phases:
                    self.dss_engine.ActiveCircuit.SetActiveElement(name)
                    active_ckt_element = self.dss_engine.ActiveCircuit.ActiveCktElement
                    active_load = param_dict[f'EConnection/aggregated_active_power/{id}'][i] * 1e-3
                    reactive_load = param_dict[f'EConnection/aggregated_reactive_power/{id}'][i] * 1e-3
                    if active_ckt_element.AllPropertyNames[property_mapping["kW"]] != "kW" or active_ckt_element.AllPropertyNames[property_mapping["kvar"]] != "kvar":
                        raise ValueError("Property mapping for kW or kvar is incorrect")
                    active_ckt_element.Properties[property_mapping["kW"]].Val = active_load
                    active_ckt_element.Properties[property_mapping["kvar"]].Val = reactive_load


    def do_load_flow(self, simulation_time : datetime = None) -> bool:
        LOGGER.debug('OpenDSS solve loadflow calculation')
        self.dss_engine.ActiveCircuit.Solution.Solve()
        converged = bool(self.dss_engine.ActiveCircuit.Solution.Converged)
        if not converged:
            LOGGER.warning(f"Load flow did not converge at simulation time {simulation_time}")
        return converged

    def warn_about_connections_without_voltage(self):
        """Log every connection bus that has a phase below NO_VOLTAGE_THRESHOLD_V, e.g. a home without a cable."""
        bus_voltage_mag = self.dss_engine.ActiveCircuit.AllBusVmag
        for bus, phases in self.connection_bus_phases.items():
            low_phases = []
            for phase in phases:
                index = self.node_index.get(f"{bus}.{phase}")
                voltage = bus_voltage_mag[index] if index is not None else 0.0
                if voltage < NO_VOLTAGE_THRESHOLD_V:
                    low_phases.append((phase, voltage))
            if len(low_phases) > 0:
                LOGGER.warning(f"Connection bus {bus} has no voltage (V < {NO_VOLTAGE_THRESHOLD_V} V) on phase(s) "
                               f"{[phase for phase, _ in low_phases]}; check that the home is connected by a cable")

    def get_phase_neutral_voltages(self, bus_volts : List[float]) -> dict:
        """|V_phase - V_neutral| per phase the home has, from the complex node voltages (AllBusVolts)."""
        result = {}
        for bus, phases in self.connection_bus_phases.items():
            neutral_index = self.node_index.get(f"{bus}.4")
            v_neutral = complex(bus_volts[2 * neutral_index], bus_volts[2 * neutral_index + 1]) if neutral_index is not None else 0j
            result[bus] = {}
            for phase in phases:
                phase_index = self.node_index.get(f"{bus}.{phase}")
                if phase_index is None:
                    continue
                v_phase = complex(bus_volts[2 * phase_index], bus_volts[2 * phase_index + 1])
                result[bus][phase] = abs(v_phase - v_neutral)
        return result

    def process_results(self) -> PowerFlowResult:
        # Process results
        active_circuit = self.dss_engine.ActiveCircuit
        BusVoltageMag = []
        TotalLineCurrentMag = []
        TotalLineCurrentLim = []
        LinePhaseCurrents = []
        TransformerPower = []
        TransformerPowerLim = []
        TransformerPhasePowers = []

        # Phase voltage magnitudes (to ground) for each node:
        LOGGER.debug('Extract voltages')
        bus_voltage_mag = active_circuit.AllBusVmag
        BusVoltageMag = [round(v, 2) for v in bus_voltage_mag]

        # Phase-neutral voltages at the homes (complex subtraction):
        bus_volts = active_circuit.AllBusVolts
        ConnectionPhaseNeutralVoltages = self.get_phase_neutral_voltages(bus_volts)

        # Phase current magnitudes for each line, terminal 1:
        LOGGER.debug('Extract current magnitudes')
        for name in self.all_line_names:
            active_circuit.SetActiveElement('Line.{0}'.format(name))
            active_ckt_element = active_circuit.ActiveCktElement
            currents_mag_ang = active_ckt_element.CurrentsMagAng
            num_conductors = active_ckt_element.NumConductors
            phase_currents = [currents_mag_ang[0], currents_mag_ang[2], currents_mag_ang[4]]
            if num_conductors >= 4:
                phase_currents.append(currents_mag_ang[6])
            LinePhaseCurrents.append(phase_currents)
            # Sum of the 3 phase magnitudes (kept for backwards compatibility; not for KPIs). Not rounded before the sum.
            TotalLineCurrentMag.append(round(sum(phase_currents[:3]), 2))
            TotalLineCurrentLim.append(float(active_ckt_element.NormalAmps))

        # Power for each transformer:
        LOGGER.debug('Extract power for each transformer')
        transformers = active_circuit.Transformers
        for name in self.all_transformer_names:
            transformers.Name = name
            transformers.Wdg = 1
            active_circuit.SetActiveElement('Transformer.{0}'.format(name))
            active_ckt_element = active_circuit.ActiveCktElement
            total_powers = active_ckt_element.TotalPowers
            TransformerPower.append(round(math.sqrt(total_powers[0] ** 2 + total_powers[1] ** 2), 2))
            TransformerPowerLim.append(float(transformers.kVA))

            # Secondary side (terminal 2) per phase. OpenDSS gives the power INTO the element, so the sign is
            # flipped: positive = towards the homes (import), negative = export.
            powers = active_ckt_element.Powers
            num_conductors = active_ckt_element.NumConductors
            secondary_start = 2 * num_conductors
            p = [-powers[secondary_start + 2 * k] for k in range(3)]
            q = [-powers[secondary_start + 2 * k + 1] for k in range(3)]
            TransformerPhasePowers.append(p + q)

        return PowerFlowResult(BusVoltageMag, TotalLineCurrentMag, TransformerPower, TotalLineCurrentLim, TransformerPowerLim,
                               LinePhaseCurrents, TransformerPhasePowers, ConnectionPhaseNeutralVoltages)

    def write_results_to_influx(self, esdl_id : EsdlId, simulation_time : datetime, power_flow_result : PowerFlowResult):
        # Write results to influxdb (measurement EnergySystem). See README for units, side and sign of every field.
        amount_written = 0
        def write(name : str, value : float):
            nonlocal amount_written
            self.influx_connector.set_time_step_data_point(esdl_id, name, simulation_time, value)
            amount_written += 1
        new_value = lambda value: round(float(value), OUTPUT_DECIMALS)

        write("loadflow_converged", 1.0 if power_flow_result.converged else 0.0)

        for d in range(len(self.all_node_names)):
            write(self.all_node_names[d], power_flow_result.bus_voltage_mag[d])

        for d, name in enumerate(self.all_line_names):
            write(name, power_flow_result.total_line_current_mag[d])
            if name.lower() not in self.unrated_line_names:
                write(f"{name}_limit", power_flow_result.total_line_current_lim[d])
            if d < len(power_flow_result.line_phase_currents):
                phase_currents = power_flow_result.line_phase_currents[d]
                for phase in range(3):
                    write(f"{name}_i{phase + 1}", new_value(phase_currents[phase]))
                if len(phase_currents) > 3:
                    write(f"{name}_in", new_value(phase_currents[3]))

        for d, name in enumerate(self.all_transformer_names):
            write(name, power_flow_result.transformer_power[d])
            write(f"{name}_limit", power_flow_result.transformer_power_lim[d])
            if d < len(power_flow_result.transformer_phase_powers):
                phase_powers = power_flow_result.transformer_phase_powers[d]
                for phase in range(3):
                    write(f"{name}_p{phase + 1}", new_value(phase_powers[phase]))
                    write(f"{name}_q{phase + 1}", new_value(phase_powers[3 + phase]))

        for bus, voltages in power_flow_result.connection_phase_neutral_voltages.items():
            for phase, voltage in voltages.items():
                write(f"{bus}_vpn{phase}", new_value(voltage))

        LOGGER.debug(f'Wrote a total of {amount_written} values to influxdb')

if __name__ == "__main__":
    helics_simulation_executor = CalculationServiceLVNetwork()
    helics_simulation_executor.start_simulation()
    helics_simulation_executor.stop_simulation()
