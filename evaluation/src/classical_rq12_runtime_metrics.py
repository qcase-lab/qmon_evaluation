"""
RQ1/RQ2 reproduction: QMON's monitoring coverage over the paper's 310-circuit
corpus at the fixed qubit budget Qmax = 24.

Every quantity is computed with the authors' own helpers, called in the order
their pipeline uses them; this script only gathers and summarizes them.
Nothing is executed on hardware or sampled; Algorithm 1 is an exact
statevector computation.

Per-circuit pipeline (circuit_metrics):

  1  Algorithm 1    crosscheck_selector: simulate the circuit gate by gate and,
                    after each gate, test every qubit it acts on for
                    separability from the rest of the register.  The locations
                    that pass are the NUMERICAL CANDIDATES.
  2  Algorithm 2    _build_operation_list: trace each candidate's backward
                    causal cone (the gates to replay) and split off FINAL
                    READS, candidates at a qubit's last gate before its
                    standard final measurement, which are read for free.
  3  Batching       _group_demands: group checkpoints after the same gate (one
                    shared replay), compute each group's ancilla demand, and
                    pack groups into batches with original qubits + ancillas
                    <= Qmax (first-fit-decreasing, with the authors' optional
                    ILP refinement).  A group that does not fit even alone is
                    dropped.
  4  Emission       _emit_batches: build the instrumented batch circuits; the
                    mid-circuit checkpoints actually instrumented are EMITTED.
  5  Layers         gate_layers: ASAP layering of the original circuit, used
                    for depth reach.

Definitions (paper, Sec. RQ1/RQ2):

  gate-qubit location   a pair (i, q) with gate i acting on qubit q; a
                        one-qubit gate gives one location, a two-qubit gate two.
  deployed checkpoint   an emitted mid-circuit checkpoint or a final read.

Metrics, one value per circuit:

  candidate_rate               candidates / locations                  (RQ1)
  deployed_location_coverage   deployed checkpoints / locations        (RQ2)
  deployed_gate_coverage       gates with >= 1 deployed checkpoint
                               / gates                                 (RQ2)
  qubit_coverage               qubits with >= 1 deployed checkpoint
                               / qubits                                (RQ2)
  depth_reach                  layer of the deepest deployed checkpoint
                               / circuit depth                         (RQ2)
  full_qubit_coverage          every qubit has a deployed checkpoint   (RQ2)

Summary statistics: per-circuit values are summarized as mean, min, P25,
median, P75 and max over circuits (percentiles by nearest rank; the median by
statistics.median).  The paper's pooled candidate rate is reported separately,
as all candidates over all locations with every circuit thrown together.
The paper reports no baselines for RQ1/RQ2, so none are computed here.

Reporting note: the paper defines its 44.54% figure as deployed checkpoints /
gate-qubit locations.  On this corpus 44.54% is the mean of deployed GATE
coverage; deployed LOCATION coverage is 40.68%.  Both are reported.

Usage (repository root, venv active):
    python extension/coverage_rq12.py

Outputs:
    outputs/coverage_rq12_per_circuit.csv   one row per circuit, every field above
    outputs/coverage_rq12_metrics.csv       the summary table, with the paper's values
"""

import csv
import math
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]          # extension/ -> repository root
sys.path.insert(0, str(REPO / "src"))               # import the authors' modules

from qiskit import QuantumCircuit
from entanglement_disturbance import resolve_circuit_corpus, DEFAULT_MANIFEST, DEFAULT_QASM_DIR
from rq1_certificate_check import crosscheck_selector                 # Algorithm 1
from coverage_rq2 import (
    QMAX,                     # 24: qubit budget per instrumented run
    _build_operation_list,    # Algorithm 2 + final-read split
    _group_demands,           # grouping, ancilla demand, FFD/ILP packing
    _emit_batches,            # builds the batch circuits
    gate_layers,              # ASAP layers -> circuit depth
)
from fast_analysis import SKIP_OPS                                    # non-gate operations

OUT_DIR = REPO / "outputs"


# ==========================================================================
# One circuit: run the authors' pipeline and compute every coverage metric.
# ==========================================================================
def circuit_metrics(key, qasm_dir):
    """Every RQ1/RQ2 coverage metric for ONE circuit, computed with the
    authors' helpers in the order of their pipeline (steps 1-5 in the module
    docstring).  Returns the raw counts alongside the ratios so pooled rates
    can be formed afterwards."""
    qc = QuantumCircuit.from_qasm_file(str(qasm_dir / key))

    # ---- Step 1: Algorithm 1 ------------------------------------------------
    # Exact gate-by-gate simulation; after each gate, every qubit it acts on is
    # tested for separability from the rest of the register (second Schmidt
    # amplitude <= 1e-12).  all_points has one row per gate-qubit location;
    # selected_points holds the locations that pass.
    check = crosscheck_selector(qc)
    all_points = check["all_points"]
    selected_rows = check["selected_points"]

    locations = {(r["gate"], r["qubit"]) for r in all_points}
    candidates = {(r["gate"], r["qubit"]) for r in selected_rows}
    # Gate count for gate coverage: measurements, barriers and other non-gate
    # operations (SKIP_OPS) are excluded.
    gate_count = sum(inst.operation.name not in SKIP_OPS for inst in qc.data)

    # ---- Step 2: Algorithm 2 ------------------------------------------------
    # operation_list  each candidate's backward causal cone (gates to replay);
    # final_reads     candidates at a qubit's last gate before its final
    #                 measurement: read by the standard measurement, no
    #                 mid-circuit monitor and no ancilla needed;
    # prebudget       the remaining candidates, which need a mid-circuit
    #                 monitor and therefore compete for the qubit budget.
    operation_list, prebudget, final_reads = _build_operation_list(qc, key, selected_rows)

    # ---- Step 3: grouping, ancilla demand, packing at Qmax = 24 -------------
    # Checkpoints after the same gate form one monitor group with one shared
    # replay.  Groups are packed into batches so that original qubits +
    # ancillas <= Qmax; infeasible_gates are the groups that exceed the budget
    # even alone and are dropped.
    group_demands, batches, infeasible_gates, _ = _group_demands(
        qc, key, operation_list, prebudget)

    # ---- Step 4: emit the batch circuits ------------------------------------
    # emitted = the mid-circuit checkpoints instrumented in some batch.
    emitted, _ = _emit_batches(qc, key, operation_list, group_demands, batches)

    # Deployed checkpoints = emitted mid-circuit checkpoints + final reads.
    deployed = emitted | final_reads
    deployed_gates = {gate for gate, _ in deployed}
    deployed_qubits = {qubit for _, qubit in deployed}

    # ---- Step 5: ASAP layers, for depth reach -------------------------------
    # Each gate is placed in the earliest layer after the latest gate on any of
    # its qubits; depth = number of layers.  layers[g] is the layer of gate g.
    layers, depth = gate_layers(qc)

    # ---- The metrics (definitions in the module docstring) ------------------
    return {
        "circuit": key,
        "num_qubits": qc.num_qubits,
        "gates": gate_count,
        "locations": len(locations),
        "candidates": len(candidates),
        "deployed": len(deployed),
        "batches": len(batches),
        "dropped_groups": len(infeasible_gates),
        # RQ1
        "candidate_rate": len(candidates) / len(locations),
        # RQ2
        "deployed_location_coverage": len(deployed) / len(locations),
        "deployed_gate_coverage": len(deployed_gates) / gate_count,   # = paper's 44.54% mean
        "qubit_coverage": len(deployed_qubits) / qc.num_qubits,
        "depth_reach": (max((layers[g] for g in deployed_gates), default=0) / depth
                        if depth else 0.0),
        "full_qubit_coverage": len(deployed_qubits) == qc.num_qubits,
    }


# ==========================================================================
# Summary helpers.
# ==========================================================================
def describe(values):
    """[mean, min, P25, median, P75, max] of a list of per-circuit values.
    P25/P75 use the nearest-rank definition (the ceil(p*n)-th smallest value);
    the median uses statistics.median, which averages the two middle values
    when n is even."""
    v = sorted(values)
    n = len(v)
    rank = lambda p: v[max(math.ceil(p * n), 1) - 1]
    return [statistics.mean(v), v[0], rank(0.25), statistics.median(v), rank(0.75), v[-1]]


def write_csv(path, header, rows):
    """Write one header row followed by `rows` to `path`."""
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


# ==========================================================================
# CLI
# ==========================================================================
def main():
    """Compute the metrics for every circuit in the authors' corpus, write the
    per-circuit table, then print and write the summary table next to the
    paper's reported values."""
    # The authors' circuit list, in their order, with each file's hash checked
    # against their manifest.
    frame = resolve_circuit_corpus(DEFAULT_MANIFEST, DEFAULT_QASM_DIR)
    qasm_dir = Path(frame["qasm_dir"])

    per_circuit = []
    for i, entry in enumerate(frame["circuits"], start=1):
        print(f"[{i}/{frame['circuit_count']}] {entry['circuit']}", flush=True)
        per_circuit.append(circuit_metrics(entry["circuit"], qasm_dir))
    n = len(per_circuit)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cols = list(per_circuit[0])
    write_csv(OUT_DIR / "coverage_rq12_per_circuit.csv", cols,
              [[r[c] for c in cols] for r in per_circuit])

    # ---- Summary table: per-circuit distributions ---------------------------
    header = ["Metric", "Mean", "Min", "P25", "Median", "P75", "Max", "Paper"]
    rows = []
    for label, field, paper in [
        ("Numerical-candidate rate (per circuit)", "candidate_rate", "-"),
        ("Deployed location coverage", "deployed_location_coverage", "44.54% (see note)"),
        ("Deployed gate coverage", "deployed_gate_coverage", "-"),
        ("Qubit coverage", "qubit_coverage", "89.75%"),
        ("Normalized depth reach", "depth_reach", "48.57%"),
    ]:
        stats = describe([r[field] for r in per_circuit])
        rows.append([label] + [f"{100 * s:.2f}%" for s in stats] + [paper])

    # ---- Pooled values (counts summed over circuits) ------------------------
    # Pooled candidate rate: all candidates / all locations.  Unlike the
    # per-circuit mean above, this weights each circuit by its location count;
    # it is the paper's RQ1 headline number.
    cand = sum(r["candidates"] for r in per_circuit)
    locs = sum(r["locations"] for r in per_circuit)
    rows.append(["Pooled numerical-candidate rate",
                 f"{cand:,} / {locs:,} = {100 * cand / locs:.2f}%", "", "", "", "", "", "39.61%"])

    full = sum(r["full_qubit_coverage"] for r in per_circuit)
    rows.append(["Circuits with full qubit coverage",
                 f"{full} / {n} ({100 * full / n:.2f}%)", "", "", "", "", "", "254 / 310"])

    # ---- Print as an aligned text table, then save --------------------------
    widths = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    line = lambda r: "  ".join(str(c).ljust(w) for c, w in zip(r, widths))
    print(f"\nRQ1/RQ2 coverage, {n} circuits, Qmax = {QMAX}\n")
    print(line(header))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(line(r))
    print("\nNote: the paper defines its 44.54% as deployed checkpoints / gate-qubit locations,"
          "\nbut 44.54% is the mean of deployed GATE coverage; location coverage is 40.68%.")
    write_csv(OUT_DIR / "coverage_rq12_metrics.csv", header, rows)


if __name__ == "__main__":
    main()