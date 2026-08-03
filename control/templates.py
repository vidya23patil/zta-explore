"""Compile-once artifacts. In production these are generated/refined by an LLM offline,
reviewed, and committed — not regenerated on every sim iteration.
"""

MIGRATION_SCRIPT_SKELETON = '''\
# Generated (Control Plane) — execute in Virtuoso / Custom Compiler (0 tokens)
# PDK map: {source_node} -> {target_node}

def scale_device(w, l, factor_w={factor_w}, factor_l={factor_l}):
    return w * factor_w, l * factor_l

def migrate_instance(inst, pdk_map):
    lib = pdk_map.get(inst.library, inst.library)
    cell = pdk_map.get(inst.cell, inst.cell)
    w, l = scale_device(inst.w, inst.l)
    fingers = max(1, int(round(inst.fingers * {finger_scale})))
    return inst._replace(library=lib, cell=cell, w=w, l=l, fingers=fingers)
'''

METRIC_ASSERTION_TEMPLATE = {
    "phase_margin_min_deg": 60.0,
    "gain_db_min": 40.0,
    "gain_margin_min_db": 10.0,
    "power_max_mw": None,
}

# Parameterized Cypher — Execution fills $params only (zero LLM)
CYPHER_PUSH_METRICS = """
MERGE (d:Design {id: $design_id})
  ON CREATE SET d.topology = $topology, d.pdk = $pdk, d.created_at = datetime()
  ON MATCH  SET d.updated_at = datetime()
WITH d
MERGE (s:Simulation {id: $sim_id})
  SET s.engine = $engine, s.type = $sim_type, s.timestamp = datetime()
MERGE (d)-[:RAN]->(s)
WITH d, s
UNWIND $metrics AS m
MERGE (met:Metric {name: m.name, corner: m.corner, sim_id: $sim_id})
  SET met.value = m.value, met.unit = m.unit
MERGE (s)-[:MEASURED]->(met)
RETURN d.id AS node_id
"""

CYPHER_BENCHMARK = """
MATCH (d:Design)-[:INSTANCE_OF|RAN*0..2]-(x)
WHERE d.topology = $topology OR d.id IS NOT NULL
MATCH (d)-[:RAN]->(:Simulation)-[:MEASURED]->(m:Metric {name: 'phase_margin'})
RETURN d.id AS design_id, m.value AS phase_margin, m.corner AS corner
ORDER BY m.value DESC
LIMIT $limit
"""
