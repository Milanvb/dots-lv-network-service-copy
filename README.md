# Calculation service for esdl_type EnergySystem:

This calculation service performs a load flow calculation based upon the active and reactive power dispatch for all of the household connections.

## Calculations
-
### load_flow_current_step 

Calculate load flow for the current timestep.
#### Input parameters
|Name            |esdl_type            |data_type            |unit            |description            |
|----------------|---------------------|---------------------|----------------|-----------------------|
|aggregated_active_power|EConnection|VECTOR|W|The aggregated active power for the EConnection.|
|aggregated_reactive_power|EConnection|VECTOR|VAr|The aggregated reactive power for the EConnection.|

#### Load model
Every home gets three single-phase loads (`<connection>_Ph1`–`_Ph3`, phase to neutral). They are constant power
(`Model=1`) as long as the voltage stays between `Vminpu=0.60` and `Vmaxpu=1.50`; outside that band OpenDSS turns them
into a constant impedance. The band is set per load (constant `LOAD_VOLTAGE_LIMITS` in `lvnetworkservice.py`).

#### Output fields
All fields are written every time step (PTU) to InfluxDB, measurement `EnergySystem`, as floats. Names are lower case,
as OpenDSS returns them. `<cable>` is the name of an `ElectricityCable`, `<trafo>` of a `Transformer`, `<node>` of an
OpenDSS bus (joints and connection buses) and `<connection>` of an `EConnection`.

|Field|Unit|Side / point|Sign / meaning|Decimals|
|-----|----|------------|--------------|--------|
|`loadflow_converged`|-|whole network|`1.0` = load flow converged, `0.0` = not converged (also logged as a warning)|-|
|`<node>.1`–`<node>.3`|V|node, phase conductor|magnitude of the voltage **to ground** (not phase-neutral)|2|
|`<node>.4`|V|node, neutral conductor|magnitude of the neutral voltage to ground|2|
|`<connection>_vpn1`–`_vpn3`|V|`EConnection` bus|phase-neutral voltage \|V<sub>phase</sub> − V<sub>neutral</sub>\| (complex subtraction). Only for the phases the home has (last character of the names of its `ElectricityNetwork`s)|3|
|`<cable>_i1`–`_i3`|A|terminal 1 (from side)|current magnitude per phase|3|
|`<cable>_in`|A|terminal 1 (from side)|neutral current magnitude. Only for 4-conductor (LV) lines; MV lines have 3|3|
|`<cable>_limit`|A|per phase|rated current (`Normamps` of the line code). **Not written** for line codes without `Normamps` (e.g. `Link`), since OpenDSS then uses a default value|-|
|`<cable>`|A|terminal 1|sum of the three phase current magnitudes. Kept for existing dashboards; **do not** use in KPIs or divide by `<cable>_limit` — use max(`_i1`, `_i2`, `_i3`) / `_limit`|2|
|`<trafo>_p1`–`_p3`|kW|secondary (LV, wye) side|active power per phase. **Positive = towards the homes (import), negative = export**|3|
|`<trafo>_q1`–`_q3`|kvar|secondary (LV, wye) side|reactive power per phase, same sign convention as `_p`|3|
|`<trafo>`|kVA|primary (MV) side|total apparent power of the three phases, including transformer losses, unsigned|2|
|`<trafo>_limit`|kVA|three phases|rated power of the transformer|-|

The per-phase transformer power is taken on the secondary side on purpose: the delta winding on the primary side
mixes the phases.

#### Log warnings
* `Load flow did not converge at simulation time ...` — the step was solved but did not converge; `loadflow_converged`
  is `0.0`.
* `Connection bus ... has no voltage` — after the first solve, every connection bus with a phase below 1 V is reported
  (typically a home without a cable to the grid).

### Relevant links
|Link             |description             |
|-----------------|------------------------|
|[EnergySystem](https://energytransition.github.io/#router/doc-content/687474703a2f2f7777772e746e6f2e6e6c2f6573646c/EnergySystem.html)|Details on the EnergySystem esdl type|
|[dss-python](https://pypi.org/project/dss-python/)|Details on the dss-python package to use OpenDSS load flow calculations|
