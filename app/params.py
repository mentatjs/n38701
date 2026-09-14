"""Parameter catalogue for the CGR-30P recording on N38701 (PA-28R-201T).

One entry per column written by the recorder.  `key` matches the column name in
the `samples` table; `csv` is the raw header text the EDC emits so the ETL can
verify column alignment rather than trusting a hard-coded position.

LIMITS ARE DEFAULTS AND MUST BE VERIFIED.  The numbers in LIMITS below were set
from the Continental TSIO-360-FB / PA-28R-201T published figures, but this file
is the single place to correct them.  Anything with `verified=False` is shown in
the UI with a caveat: treat it as a starting point, not as airworthiness data.
"""

# --- engine / airframe limits -------------------------------------------------
# Bounds: lo_red / lo_amber ... amber / red.  Any bound may be omitted.
#
#   verified=True   published figure for the TSIO-360-FB / PA-28R-201T.
#   verified=False  a working threshold, NOT an airworthiness limit.  Where a
#                   channel has no published red line the bound is set from
#                   N38701's own cruise distribution (see `source`) so it flags
#                   departures from how this engine normally runs - confirm
#                   anything you intend to act on against the POH.
#
#   gate            engine regime the check applies in.  Oil pressure below
#                   30 psi at idle is normal and below 30 psi in cruise is not,
#                   so a limit without a regime produces thousands of
#                   meaningless hits.
#                     running = RPM > 500   cruise = RPM > 1200   power = RPM > 2000
LIMITS = {
    "cht1":  dict(amber=420, red=460, verified=True, gate="running",
                  note="Continental TSIO-360 maximum CHT 460 F"),
    "cht2":  dict(amber=420, red=460, verified=True, gate="running"),
    "cht3":  dict(amber=420, red=460, verified=True, gate="running"),
    "cht4":  dict(amber=420, red=460, verified=True, gate="running"),
    "cht5":  dict(amber=420, red=460, verified=True, gate="running"),
    "cht6":  dict(amber=420, red=460, verified=True, gate="running"),
    "cht_h": dict(amber=420, red=460, verified=True, gate="running"),
    "cht_d": dict(amber=100, red=130, verified=False, gate="power",
                  note="Cylinder-to-cylinder CHT spread - no published limit",
                  source="N38701 cruise history: median 71 F, p99 93 F, max 127 F"),

    "turbo_inlet_t": dict(amber=1600, red=1650, verified=True, gate="running",
                          note="TIT red line 1650 F"),
    "egt_d": dict(amber=200, red=275, verified=False, gate="power",
                  note="EGT spread - no published limit; a step change matters "
                       "more than the absolute value",
                  source="N38701 cruise history: median 65 F, p99 145 F, max 274 F"),

    "oil_temp":  dict(amber=225, red=240, verified=True, gate="running",
                      note="Maximum oil temperature 240 F"),
    "oil_press": dict(lo_red=10, verified=True, gate="running",
                      note="10 psi minimum; green arc 30-60 psi, 100 psi maximum cold"),
    "oil_press_cruise": dict(),   # placeholder - see OIL_PRESS_CRUISE below

    "rpm": dict(red=2575, verified=True, gate="running",
                note="Maximum 2575 RPM - take-off power sits on this number, so "
                     "there is no caution band below it"),
    "mp":  dict(amber=40.0, red=41.0, verified=True, gate="running",
                note="Maximum manifold pressure 41.0 inHg"),

    "volts": dict(lo_red=11.5, lo_amber=12.5, amber=15.0, red=15.5,
                  verified=False, gate="cruise",
                  note="14 V system, checked only with the alternator expected "
                       "online; confirm the regulator set point",
                  source="N38701 cruise history: 14.3 V median, very tight"),
    "amps":  dict(amber=55, red=70, verified=False, gate="running",
                  note="Confirm the alternator rating for this installation"),

    "fuel_pressure": dict(red=19, verified=False, gate="running",
                          note="No bounds set - enter the POH green/red arcs here"),
    "fuel_flow":     dict(amber=22.0, red=26.0, verified=False, gate="power",
                          note="No published red line; flags an abnormal flow for "
                               "this engine",
                          source="N38701 cruise history: median 11.0, p99 20.1, max 25.9 gph"),
}
# Oil pressure has two regimes: the 10 psi floor applies whenever the engine
# turns, while the 30 psi green-arc bottom and the 100 psi ceiling only mean
# something at power.  Checked separately so neither produces idle noise.
OIL_PRESS_CRUISE = dict(lo_amber=30, red=100, gate="power", verified=True,
                        note="Green arc bottom 30 psi / 100 psi maximum, checked "
                             "at cruise power only")
LIMITS.pop("oil_press_cruise")

# RPM above which each gate is considered satisfied.
GATES = {"running": 500, "cruise": 1200, "power": 2000}

# Physically implausible sample-to-sample jumps.  Used to flag corrupt samples
# (the raw data contains e.g. a CHT of 8722 F and a TIT of 26018 F).
PLAUSIBLE = {
    "cht1": (0, 600), "cht2": (0, 600), "cht3": (0, 600),
    "cht4": (0, 600), "cht5": (0, 600), "cht6": (0, 600),
    "cht": (0, 600), "cht_h": (0, 600), "cht_d": (0, 400),
    "egt1": (0, 2000), "egt2": (0, 2000), "egt3": (0, 2000),
    "egt4": (0, 2000), "egt5": (0, 2000), "egt6": (0, 2000),
    "egt": (0, 2000), "egt_h": (0, 2000), "egt_d": (0, 1000),
    "turbo_inlet_t": (0, 2000),
    "oil_temp": (-40, 350), "oil_press": (0, 150),
    "rpm": (0, 3500), "rpm_left": (0, 3500), "rpm_right": (0, 3500),
    "mp": (0, 60), "volts": (0, 40), "amps": (-150, 150),
    "fuel_flow": (0, 60), "fuel_pressure": (0, 100),
    "hp": (0, 150), "temp_comp": (-80, 200),
}

# Sentinel strings the EDC writes in place of a reading.
FAULT_CODES = {
    "A2D": "Analog-to-digital converter fault - the probe channel did not convert",
    "OVR": "Reading over range for the channel",
    "REF": "Reference voltage fault on the channel",
    "OPN": "Probe open circuit",
    "SHT": "Probe short circuit",
}

# (key, csv header text, label, unit, group, kind)
#   kind: num  = numeric measurement
#         hm   = "H:M" duration string
#         text = free text
_SPEC = [
    ("wall_time",            "TIME",             "Clock time",            "",      "time",     "text"),
    ("fuel_quanty",          "SEL TANK QTY",     "Selected tank qty",     "gal",   "fuel",     "tank"),
    ("rpm_left",             "RPMLEFT;RPM",      "RPM (left pickup)",     "rpm",   "engine",   "num"),
    ("rpm_right",            "RPMRIGHT;RPM",     "RPM (right pickup)",    "rpm",   "engine",   "num"),
    ("rpm",                  "RPM;***",          "RPM",                   "rpm",   "engine",   "num"),
    ("mp",                   "MP;InHg",          "Manifold pressure",     "inHg",  "engine",   "num"),
    ("temp_comp",            "TEMP COMP;*F",     "Compartment temp",      "F",     "engine",   "num"),
    ("volts",                "VOLTS;V",          "Bus volts",             "V",     "electrical", "num"),
    ("volts_ann",            "VOLTS    ANN;V",   "Volts annunciator",     "V",     "electrical", "num"),
    ("amps",                 "AMPS;A",           "Amps",                  "A",     "electrical", "num"),
    ("fuel_flow",            "FLOW;GPH",         "Fuel flow",             "gph",   "fuel",     "num"),
    ("egt1",                 "EGT1;*F",          "EGT 1",                 "F",     "egt",      "num"),
    ("egt2",                 "EGT2;*F",          "EGT 2",                 "F",     "egt",      "num"),
    ("egt3",                 "EGT3;*F",          "EGT 3",                 "F",     "egt",      "num"),
    ("egt4",                 "EGT4;*F",          "EGT 4",                 "F",     "egt",      "num"),
    ("egt5",                 "EGT5;*F",          "EGT 5",                 "F",     "egt",      "num"),
    ("egt6",                 "EGT6;*F",          "EGT 6",                 "F",     "egt",      "num"),
    ("egt",                  "EGT:;***",         "EGT (selected)",        "F",     "egt",      "num"),
    ("egt_d",                "EGT-D:;***",       "EGT spread",            "F",     "egt",      "num"),
    ("egt_h",                "EGT-H:;***",       "EGT hottest",           "F",     "egt",      "num"),
    ("cht1",                 "CHT1;*F",          "CHT 1",                 "F",     "cht",      "num"),
    ("cht2",                 "CHT2;*F",          "CHT 2",                 "F",     "cht",      "num"),
    ("cht3",                 "CHT3;*F",          "CHT 3",                 "F",     "cht",      "num"),
    ("cht4",                 "CHT4;*F",          "CHT 4",                 "F",     "cht",      "num"),
    ("cht5",                 "CHT5;*F",          "CHT 5",                 "F",     "cht",      "num"),
    ("cht6",                 "CHT6;*F",          "CHT 6",                 "F",     "cht",      "num"),
    ("cht",                  "CHT:;***",         "CHT (selected)",        "F",     "cht",      "num"),
    ("cht_d",                "CHT-D:;***",       "CHT spread",            "F",     "cht",      "num"),
    ("cht_h",                "CHT-H:;***",       "CHT hottest",           "F",     "cht",      "num"),
    ("fuel_pressure",        "FUEL P;PSI",       "Fuel pressure",         "psi",   "fuel",     "num"),
    ("fuel_pressure_ann",    "FUEL P   ANN;PSI", "Fuel press annunciator","psi",   "fuel",     "num"),
    ("udp",                  "UDP;PSI",          "UDP",                   "psi",   "engine",   "num"),
    ("oil_press",            "OIL P;PSI",        "Oil pressure",          "psi",   "engine",   "num"),
    ("oil_press_ann",        "OIL P    ANN;PSI", "Oil press annunciator", "psi",   "engine",   "num"),
    ("oil_temp",             "OIL T;*F",         "Oil temperature",       "F",     "engine",   "num"),
    ("oil_temp_ann",         "OIL T    ANN;*F",  "Oil temp annunciator",  "F",     "engine",   "num"),
    ("turbo_inlet_t",        "TIT;*F",           "TIT",                   "F",     "egt",      "num"),
    ("hp",                   "HP;%",             "Power",                 "%",     "engine",   "num"),
    ("flight_hours",         "FLT;HRS",          "Flight hours",          "hr",    "trip",     "num"),
    ("estimated_total_fuel", "EST  TOTAL;GAL",   "Est. total fuel",       "gal",   "fuel",     "num"),
    ("range",                "RANGE;NM",         "Range",                 "nm",    "trip",     "num"),
    ("dist_to_dest",         "TO DEST;NM",       "Distance to dest",      "nm",    "trip",     "num"),
    ("dist_at_dest",         "AT DEST;NM",       "Distance at dest",      "nm",    "trip",     "num"),
    ("fuel_remain",          "REMAIN;GAL",       "Fuel remaining",        "gal",   "fuel",     "num"),
    ("fuel_to_dest",         "TO DEST;GAL",      "Fuel to dest",          "gal",   "fuel",     "num"),
    ("fuel_at_dest",         "AT DEST;GAL",      "Fuel at dest",          "gal",   "fuel",     "num"),
    ("time_to_empty",        "TO EMPTY;H:M",     "Time to empty",         "h:m",   "fuel",     "hm"),
    ("time_to_dest",         "TO DEST;H:M",      "Time to dest",          "h:m",   "trip",     "hm"),
    ("time_at_dest",         "AT DEST;H:M",      "Time at dest",          "h:m",   "trip",     "hm"),
    ("distance",             "DISTANCE;NM",      "Distance flown",        "nm",    "trip",     "num"),
    ("flight_time",          "TIME;H:M",         "Elapsed time",          "h:m",   "trip",     "hm"),
    ("fuel_quantity",        "QUANTITY;GAL",     "Fuel quantity",         "gal",   "fuel",     "num"),
    ("flight_fuel",          "FLIGHT;GAL",       "Fuel used this flight", "gal",   "fuel",     "num"),
    ("fuel_since_add",       "SINCE ADD;GAL",    "Fuel since last add",   "gal",   "fuel",     "num"),
    ("fuel_economy",         "ECONOMY;MPG",      "Fuel economy",          "nmpg",  "fuel",     "num"),
    ("fuel_engine",          "ENGINE;GPH",       "Engine fuel flow",      "gph",   "fuel",     "num"),
    ("tank_switch_in",       "SWITCH IN;H:M",    "Tank switch in",        "s",     "fuel",     "num"),
    ("tank_switch_ann",      "SWTCH    ANN; ",   "Tank switch annunc.",   "",      "fuel",     "num"),
    ("fuel_ann",             "FUEL     ANN; ",   "Fuel annunciator",      "",      "fuel",     "num"),
    ("gps_altitude",         "GPS Altitude",     "GPS altitude",          "ft",    "gps",      "num"),
    ("ground_speed",         "Gnd Speed",        "Ground speed",          "kt",    "gps",      "num"),
    ("waypoint",             "Wpt",              "Waypoint",              "",      "gps",      "text"),
    ("distance_to_waypoint", "Dist to Wpt",      "Distance to waypoint",  "nm",    "gps",      "num"),
    ("distance_to_dest",     "Dist to Dest",     "Distance to dest (GPS)","nm",    "gps",      "num"),
    ("latitude",             "Latitude",         "Latitude",              "",      "gps",      "text"),
    ("longitude",            "Longitude",        "Longitude",             "",      "gps",      "text"),
]

GROUPS = {
    "engine":     "Engine",
    "cht":        "Cylinder head temps",
    "egt":        "Exhaust gas / turbine temps",
    "fuel":       "Fuel",
    "electrical": "Electrical",
    "trip":       "Trip computer",
    "gps":        "GPS (not connected on this unit)",
    "time":       "Time",
}

PARAMS = [
    dict(key=k, csv=c, label=lab, unit=u, group=g, kind=kind,
         limits=LIMITS.get(k), plausible=PLAUSIBLE.get(k))
    for (k, c, lab, u, g, kind) in _SPEC
]
BY_KEY = {p["key"]: p for p in PARAMS}
COLUMNS = [p["key"] for p in PARAMS]

NUMERIC = [p["key"] for p in PARAMS if p["kind"] in ("num", "hm", "tank")]
# Channels that carry a probe and can therefore report a fault code.
PROBE_CHANNELS = [p["key"] for p in PARAMS
                  if p["group"] in ("engine", "cht", "egt", "electrical", "fuel")
                  and p["kind"] == "num"]

# Charting defaults: which params to show when a flight is first opened.
DEFAULT_SERIES = ["rpm", "mp", "cht_h", "turbo_inlet_t", "oil_temp", "fuel_flow"]
