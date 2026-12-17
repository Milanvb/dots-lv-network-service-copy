from datetime import datetime
import os
import unittest
from uuid import uuid4

from esdl import EConnection, EnergySystem, ElectricityCable, ElectricityNetwork, InPort, Joint, OutPort, Transformer
from lvnetworkservice.lvnetworkservice import CalculationServiceLVNetwork
from dots_infrastructure.DataClasses import SimulatorConfiguration, TimeStepInformation
from dots_infrastructure.test_infra.InfluxDBMock import InfluxDBMock
import helics as h
from esdl.esdl_handler import EnergySystemHandler
from pathlib import Path

from dots_infrastructure import CalculationServiceHelperFunctions


BROKER_TEST_PORT = 23404
START_DATE_TIME = datetime(2024, 1, 1, 0, 0, 0)
SIMULATION_DURATION_IN_SECONDS = 960


def simulator_environment_e_connection():
    return SimulatorConfiguration("EConnection", ["06c59a5e-aa84-4a4d-90db-56fbe4eb266c"], "Mock-Econnection",
                                  "127.0.0.1", BROKER_TEST_PORT, "test-id", SIMULATION_DURATION_IN_SECONDS,
                                  START_DATE_TIME, "test-host", "test-port", "test-username", "test-password",
                                  "test-database-name", h.HelicsLogLevel.DEBUG, ["PVInstallation", "EConnection"])


class Test(unittest.TestCase):

    def setUp(self):
        CalculationServiceHelperFunctions.get_simulator_configuration_from_environment = simulator_environment_e_connection

    def int_service_and_get_energy_system(self, test_file : str) -> tuple[CalculationServiceLVNetwork, EnergySystem]:
        esh = EnergySystemHandler()
        esh.load_file(test_file)
        service = CalculationServiceLVNetwork()
        service.influx_connector = InfluxDBMock()
        service.dss_file_name = "main.dss"
        energy_system = esh.get_energy_system()
        service.init_calculation_service(esh.get_energy_system())
        return service, energy_system
    
    def get_total_active_and_reactive_power(self, service: CalculationServiceLVNetwork, swing_node_trafo_name : str) -> tuple[float, float, float, float]:
        active_circuit = service.dss_engine.ActiveCircuit
        active_power_losses = active_circuit.Losses[0] * 1e-3
        reactive_power_losses = active_circuit.Losses[1] * 1e-3
        active_circuit.SetActiveElement(swing_node_trafo_name)
        transformer_powers = active_circuit.ActiveElement.Powers
        total_active_power_transformer = sum([transformer_powers[0], transformer_powers[2], transformer_powers[4], transformer_powers[6]])
        total_reactive_power_transformer = sum([transformer_powers[1], transformer_powers[3], transformer_powers[5], transformer_powers[7]])
        return total_active_power_transformer, total_reactive_power_transformer, active_power_losses, reactive_power_losses
    
    def tearDown(self):
        os.remove(Path("main.dss"))

    def test_power_flow_input_power_equals_output_power(self):
        pathlist = Path("").glob('**/*.esdl')
        for path in pathlist:
            path_in_str = str(path) 
            with self.subTest(f"Test esdl file {path_in_str}"):
                # Arrange
                service, energy_system = self.int_service_and_get_energy_system(path_in_str)

                params = {}
                econnections = [asset for asset in energy_system.eAllContents() if isinstance(asset, EConnection)]
                for econnection in econnections:
                    params[f"EConnection/aggregated_active_power/{econnection.id}"] = [1000, 1000, 1000]
                    params[f"EConnection/aggregated_reactive_power/{econnection.id}"] = [0, 0, 0]

                # Execute
                ret_val = service.load_flow_current_step(params, datetime(2024, 1, 1), TimeStepInformation(1, 2), "test-id",
                                                         energy_system)

                # Assert
                # Every home voltage (to ground or phase-neutral) is non-zero. Currents such as
                # cablehome*_in are not checked: the neutral current is ~0 A under a balanced load.
                written_datapoints = service.influx_connector.data_points
                for data_point in written_datapoints:
                    is_home_voltage = (data_point.output_name in service.all_node_names and not data_point.output_name.endswith(".4")) \
                        or "_vpn" in data_point.output_name
                    if "home" in data_point.output_name and is_home_voltage:
                        self.assertNotEqual(data_point.value, 0)
    
                total_active_power_params = sum([sum(params[key]) * 1e-3 for key in params.keys() if "aggregated_active_power" in key])
                total_reactive_power_params = sum([sum(params[key]) * 1e-3 for key in params.keys() if "aggregated_reactive_power" in key])
                
                total_active_power, total_reactive_power, active_power_losses, reactive_power_losses = self.get_total_active_and_reactive_power(service, "Transformer.Transformer1")

                self.assertAlmostEqual(total_active_power_params + active_power_losses, total_active_power, delta=1e-1)
                self.assertAlmostEqual(total_reactive_power_params + reactive_power_losses, total_reactive_power, delta=1e-1)


    def test_init_builds_dss_file_correctly(self):
        pathlist = Path("").glob('**/*.esdl')
        for path in pathlist:
            path_in_str = str(path) 
            with self.subTest(f"Test esdl file {path_in_str}"):
                service, energy_system = self.int_service_and_get_energy_system(path_in_str)
                dss_content = []
                with open(service.dss_file_name, "r") as f:
                    dss_content = f.readlines()

                lines_section_start = dss_content.index(service.lines_section_start_marker) + 1
                amount_of_lines_dss = dss_content[lines_section_start:].index("\n")
                trafo_section_start = dss_content.index(service.transformer_section_start_marker) + 1
                amount_of_transformers_dss = dss_content[trafo_section_start:].index("\n")
                load_section_start = dss_content.index(service.load_definition_section_start_marker) + 1
                amount_of_loads_dss = dss_content[load_section_start:].index("\n")

                amount_of_electricity_cables = len([element for element in energy_system.eAllContents() if isinstance(element, ElectricityCable)])
                amount_of_transformers = len([element for element in energy_system.eAllContents() if isinstance(element, Transformer)])
                amount_of_econnections = len([element for element in energy_system.eAllContents() if isinstance(element, EConnection)])

                self.assertEqual(amount_of_lines_dss, amount_of_electricity_cables)
                self.assertEqual(amount_of_transformers, amount_of_transformers_dss)
                self.assertEqual(amount_of_econnections * 3, amount_of_loads_dss)


    def test_correct_values_are_written_to_the_correct_fields(self):
        # Arrange
        service, energy_system = self.int_service_and_get_energy_system("test.esdl")

        params = {}
        econnections = [asset for asset in energy_system.eAllContents() if isinstance(asset, EConnection)]
        for econnection in econnections:
            params[f"EConnection/aggregated_active_power/{econnection.id}"] = [1000, 1000, 1000]
            params[f"EConnection/aggregated_reactive_power/{econnection.id}"] = [0, 0, 0]

        # Execute
        ret_val = service.load_flow_current_step(params, datetime(2024, 1, 1), TimeStepInformation(1, 2), "test-id",
                                                 energy_system)

        # Assert
        data_points_expected_values = {
            "transformer1_limit" : 250.0,
            "cable1" : 39.150000000000006,
            "cable1_limit" : 239.0,
            "connectionhome2.1" : 230.05,
        }
        written_datapoints = service.influx_connector.data_points
        for data_point in written_datapoints:
            if data_point.output_name in data_points_expected_values:
                self.assertAlmostEqual(data_point.value, data_points_expected_values[data_point.output_name], delta=1e-1)

    # ------------------------------------------------------------------
    # Helpers for the per-phase output tests
    # ------------------------------------------------------------------

    def load_energy_system(self, test_file : str = "test.esdl") -> EnergySystem:
        esh = EnergySystemHandler()
        esh.load_file(test_file)
        return esh.get_energy_system()

    def init_service(self, energy_system : EnergySystem) -> CalculationServiceLVNetwork:
        service = CalculationServiceLVNetwork()
        service.influx_connector = InfluxDBMock()
        service.dss_file_name = "main.dss"
        service.init_calculation_service(energy_system)
        return service

    def make_params(self, energy_system : EnergySystem, active_power_w : list, reactive_power_var : list = None) -> dict:
        reactive_power_var = reactive_power_var if reactive_power_var is not None else [0, 0, 0]
        params = {}
        for econnection in [asset for asset in energy_system.eAllContents() if isinstance(asset, EConnection)]:
            params[f"EConnection/aggregated_active_power/{econnection.id}"] = list(active_power_w)
            params[f"EConnection/aggregated_reactive_power/{econnection.id}"] = list(reactive_power_var)
        return params

    def run_step(self, service : CalculationServiceLVNetwork, energy_system : EnergySystem, params : dict) -> dict:
        service.influx_connector.data_points.clear()
        service.load_flow_current_step(params, datetime(2024, 1, 1), TimeStepInformation(1, 2), "test-id", energy_system)
        return {data_point.output_name : data_point.value for data_point in service.influx_connector.data_points}

    def get_asset(self, energy_system : EnergySystem, name : str):
        return next(asset for asset in energy_system.eAllContents() if getattr(asset, "name", None) == name)

    def add_joint(self, energy_system : EnergySystem, name : str) -> Joint:
        joint = Joint(id=str(uuid4()), name=name)
        joint.port.append(InPort(id=str(uuid4()), name="In"))
        joint.port.append(OutPort(id=str(uuid4()), name="Out"))
        energy_system.instance[0].area.asset.append(joint)
        return joint

    def connect(self, asset_from, asset_to):
        """Connect the OutPort of asset_from to the InPort of asset_to."""
        out_port = next(port for port in asset_from.port if isinstance(port, OutPort))
        in_port = next(port for port in asset_to.port if isinstance(port, InPort))
        in_port.connectedTo.append(out_port)

    def add_transformer(self, energy_system : EnergySystem, name : str, asset_type : str, primary_joint : Joint):
        transformer = Transformer(id=str(uuid4()), name=name, assetType=asset_type, voltagePrimary=10.0, voltageSecundary=0.38)
        transformer.port.append(InPort(id=str(uuid4()), name="In"))
        transformer.port.append(OutPort(id=str(uuid4()), name="Out"))
        energy_system.instance[0].area.asset.append(transformer)
        secondary_joint = self.add_joint(energy_system, f"Node{name}")
        self.connect(primary_joint, transformer)
        self.connect(transformer, secondary_joint)

    def add_cable(self, energy_system : EnergySystem, name : str, asset_type : str, joint_from : Joint, joint_to : Joint, length : float):
        cable = ElectricityCable(id=str(uuid4()), name=name, assetType=asset_type, length=length)
        cable.port.append(InPort(id=str(uuid4()), name="In"))
        cable.port.append(OutPort(id=str(uuid4()), name="Out"))
        energy_system.instance[0].area.asset.append(cable)
        self.connect(joint_from, cable)
        self.connect(cable, joint_to)

    def split_loaded_lines(self, service : CalculationServiceLVNetwork, fields : dict) -> list:
        """Return the lines that carry load. Dead-end lines (cable5-8 in test.esdl feed no home) must carry
        no current on any conductor."""
        loaded_lines = []
        for line in service.all_line_names:
            currents = [fields[f"{line}_i1"], fields[f"{line}_i2"], fields[f"{line}_i3"], fields[f"{line}_in"]]
            if max(currents) > 0.1:
                loaded_lines.append(line)
            else:
                with self.subTest(dead_end_line=line):
                    self.assertTrue(all(current < 0.01 for current in currents))
        self.assertGreaterEqual(len(loaded_lines), 3)
        return loaded_lines

    def make_home_single_phase(self, energy_system : EnergySystem, building_name : str, phase : int):
        building = self.get_asset(energy_system, building_name)
        for network in [asset for asset in building.asset if isinstance(asset, ElectricityNetwork)]:
            if not network.name.endswith(str(phase)):
                building.asset.remove(network)

    # ------------------------------------------------------------------
    # D1 - D7: per-phase outputs
    # ------------------------------------------------------------------

    def test_d1_balanced_load_gives_equal_phase_currents(self):
        energy_system = self.load_energy_system()
        service = self.init_service(energy_system)

        fields = self.run_step(service, energy_system, self.make_params(energy_system, [1000, 1000, 1000]))

        loaded_lines = self.split_loaded_lines(service, fields)
        for line in loaded_lines:
            with self.subTest(line=line):
                i1, i2, i3, i_n = fields[f"{line}_i1"], fields[f"{line}_i2"], fields[f"{line}_i3"], fields[f"{line}_in"]
                # Equal up to the small asymmetry of the cable impedance matrices.
                self.assertAlmostEqual(i1, i2, delta=0.01 * i1)
                self.assertAlmostEqual(i1, i3, delta=0.01 * i1)
                self.assertLess(i_n, 0.01 * i1)
                self.assertAlmostEqual(i1 + i2 + i3, fields[line], delta=0.01)

    def test_d2_load_on_phase_2_only(self):
        energy_system = self.load_energy_system()
        service = self.init_service(energy_system)

        fields = self.run_step(service, energy_system, self.make_params(energy_system, [0, 3000, 0]))

        loaded_lines = self.split_loaded_lines(service, fields)
        for line in loaded_lines:
            with self.subTest(line=line):
                i1, i2, i3, i_n = fields[f"{line}_i1"], fields[f"{line}_i2"], fields[f"{line}_i3"], fields[f"{line}_in"]
                self.assertGreater(i2, 1.0)
                self.assertLess(i1, 0.01 * i2)
                self.assertLess(i3, 0.01 * i2)
                self.assertAlmostEqual(i_n, i2, delta=0.01 * i2)

    def test_d3_transformer_phase_power_equals_loads_plus_line_losses(self):
        energy_system = self.load_energy_system()
        service = self.init_service(energy_system)

        for case, power_per_phase_w in [("load", 2000), ("net PV", -3000)]:
            with self.subTest(case=case):
                params = self.make_params(energy_system, [power_per_phase_w] * 3, [200, 200, 200])
                fields = self.run_step(service, energy_system, params)

                total_load_kw = sum(sum(value) * 1e-3 for key, value in params.items() if "aggregated_active_power" in key)
                total_load_kvar = sum(sum(value) * 1e-3 for key, value in params.items() if "aggregated_reactive_power" in key)
                line_losses_kw, line_losses_kvar = service.dss_engine.ActiveCircuit.LineLosses
                p_total = sum(fields[f"transformer1_p{phase}"] for phase in range(1, 4))
                q_total = sum(fields[f"transformer1_q{phase}"] for phase in range(1, 4))

                self.assertAlmostEqual(p_total, total_load_kw + line_losses_kw, delta=0.01)
                self.assertAlmostEqual(q_total, total_load_kvar + line_losses_kvar, delta=0.01)
                if power_per_phase_w > 0:
                    self.assertGreater(p_total, 0)
                    for phase in range(1, 4):
                        self.assertGreater(fields[f"transformer1_p{phase}"], 0)
                else:
                    self.assertLess(p_total, 0)
                    for phase in range(1, 4):
                        self.assertLess(fields[f"transformer1_p{phase}"], 0)

    def test_d4_complex_voltages_match_magnitudes_and_no_load_vpn(self):
        energy_system = self.load_energy_system()
        service = self.init_service(energy_system)

        fields = self.run_step(service, energy_system, self.make_params(energy_system, [0, 0, 0]))

        active_circuit = service.dss_engine.ActiveCircuit
        bus_volts = active_circuit.AllBusVolts
        bus_vmag = active_circuit.AllBusVmag
        self.assertEqual(len(bus_volts), 2 * len(bus_vmag))
        self.assertEqual(len(bus_vmag), len(service.all_node_names))
        for i in range(len(bus_vmag)):
            self.assertAlmostEqual(abs(complex(bus_volts[2 * i], bus_volts[2 * i + 1])), bus_vmag[i], delta=1e-6)

        vpn_fields = {name : value for name, value in fields.items() if "_vpn" in name}
        self.assertEqual(len(vpn_fields), 3 * 3)
        for name, value in vpn_fields.items():
            with self.subTest(field=name):
                self.assertGreater(value, 0)
                self.assertLessEqual(value, 253.0)

    def test_d5_constant_power_below_095_pu(self):
        energy_system = self.load_energy_system()
        service = self.init_service(energy_system)
        power_per_phase_w = 15000

        fields = self.run_step(service, energy_system, self.make_params(energy_system, [power_per_phase_w] * 3))

        # Precondition: the load pulls at least one home below 0.95 p.u. (230 V base).
        lowest_vpn = min(value for name, value in fields.items() if "_vpn" in name)
        self.assertLess(lowest_vpn, 0.95 * 230)
        self.assertEqual(fields["loadflow_converged"], 1.0)

        active_circuit = service.dss_engine.ActiveCircuit
        for loads in service.ems_list.values():
            for load in loads:
                with self.subTest(load=load):
                    active_circuit.SetActiveElement(load)
                    # Single-phase load between phase and neutral: the load power is the sum over both
                    # conductors (the neutral is not at 0 V).
                    powers = active_circuit.ActiveCktElement.Powers
                    solved_kw = powers[0] + powers[2]
                    self.assertAlmostEqual(solved_kw, power_per_phase_w * 1e-3, delta=1e-3)

    def test_d6_three_transformers_give_three_limits(self):
        energy_system = self.load_energy_system()
        primary_joint = self.get_asset(energy_system, "Node10")
        self.add_transformer(energy_system, "Transformer2", "10750_9750_400_100_5", primary_joint)
        self.add_transformer(energy_system, "Transformer3", "10750_9750_398_200_5", primary_joint)
        service = self.init_service(energy_system)

        fields = self.run_step(service, energy_system, self.make_params(energy_system, [1000, 1000, 1000]))

        self.assertEqual(fields["transformer1_limit"], 250.0)
        self.assertEqual(fields["transformer2_limit"], 100.0)
        self.assertEqual(fields["transformer3_limit"], 200.0)

    def test_d7_no_link_limit_single_phase_vpn_and_convergence(self):
        energy_system = self.load_energy_system()
        self.add_cable(energy_system, "Link1", "Link", self.get_asset(energy_system, "Node2"),
                       self.get_asset(energy_system, "Node8"), 10.0)
        self.make_home_single_phase(energy_system, "Home3", 2)
        service = self.init_service(energy_system)

        fields = self.run_step(service, energy_system, self.make_params(energy_system, [0, 1000, 0]))

        # Unrated link cable: currents yes, limit no. Rated cables keep their limit.
        self.assertIn("link1", fields)
        self.assertIn("link1_i1", fields)
        self.assertEqual([name for name in fields if name.startswith("link") and name.endswith("_limit")], [])
        self.assertIn("cable1_limit", fields)

        # Single-phase home: only its own phase-neutral voltage.
        self.assertIn("connectionhome3_vpn2", fields)
        self.assertNotIn("connectionhome3_vpn1", fields)
        self.assertNotIn("connectionhome3_vpn3", fields)
        for phase in range(1, 4):
            self.assertIn(f"connectionhome1_vpn{phase}", fields)

        self.assertIn("loadflow_converged", fields)
        self.assertIsInstance(fields["loadflow_converged"], float)
        self.assertEqual(fields["loadflow_converged"], 1.0)

    # ------------------------------------------------------------------
    # A2 / A3: convergence and homes without voltage
    # ------------------------------------------------------------------

    def test_not_converged_is_written_as_zero_with_warning(self):
        energy_system = self.load_energy_system()
        service = self.init_service(energy_system)
        service.dss_engine.Text.Command = "Set MaxIterations=1"

        with self.assertLogs("CS-Logger", level="WARNING") as logs:
            fields = self.run_step(service, energy_system, self.make_params(energy_system, [15000, 15000, 15000]))

        self.assertEqual(fields["loadflow_converged"], 0.0)
        self.assertIsInstance(fields["loadflow_converged"], float)
        self.assertTrue(any("did not converge" in message and "2024-01-01" in message for message in logs.output))

    def test_home_without_cable_is_reported(self):
        energy_system = self.load_energy_system()
        cable_home3 = self.get_asset(energy_system, "CableHome3")
        for port in cable_home3.port:
            port.connectedTo.clear()
        energy_system.instance[0].area.asset.remove(cable_home3)
        service = self.init_service(energy_system)

        with self.assertLogs("CS-Logger", level="WARNING") as logs:
            self.run_step(service, energy_system, self.make_params(energy_system, [1000, 1000, 1000]))

        no_voltage_warnings = [message for message in logs.output if "has no voltage" in message]
        self.assertEqual(len(no_voltage_warnings), 1)
        self.assertIn("connectionhome3", no_voltage_warnings[0])



if __name__ == '__main__':
    unittest.main()
