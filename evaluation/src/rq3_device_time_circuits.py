"""
RQ3 device-time estimates on fake IBM backends.

Nothing is actually executed or simulated.  Detection outcomes come from the authors'
stored RQ3 artifacts (results/rq3/rq3_mutant.pkl, rq3_falsealarm.pkl), which
rq3_realexec_eval.py produced under its noise-free execution semantics.  This
script answers a separate question: if every program that the RQ3 protocol
runs were submitted to an IBM device, how long would ONE shot of it take?

Each such program is rebuilt with the same helpers the evaluator uses,
compiled for a fake backend with IBM's preset pass manager, and timed with
QuantumCircuit.estimate_duration: the longest path through the ALAP-scheduled
circuit, using the backend's calibrated per-qubit duration of every gate,
measurement and reset.  Part 2 (rq3_device_time_metrics.py) turns the
per-shot duration D into run time,

    T_run = O_job + S * (t_rep + t_init + D),        S = 8192 shots,

following IBM's "Estimate job run time" guidance (O_job = per-job overhead,
t_rep = repetition delay, t_init = reset/initialization), and joins it with
the stored detection outcomes.

Programs timed for each of the 238 RQ3 circuits (Qmax = 24):

  original      The uninstrumented circuit.  Reference for the transpilation
                overhead ratios; the RQ3 protocol itself never runs it.
  qmon          One instrumented monitoring circuit per batch of the STORED
                Qmax=24 plan, built with generate_monitoring_circuit exactly as
                make_qmon_joint_ctx builds it.  A full check runs B of them.
  statistical   Huang & Martonosi (ISCA'19): prefix up to and including the
                checkpoint gate, then measure_all (run_statistical).  The
                program depends only on the gate index, so it is built once
                per distinct gate; checkpoints on other qubits of the same
                gate share its duration.
  liu           Liu, Byrd & Zhou (ASPLOS'20): prefix plus the authors'
                classical or arbitrary-superposition assertion ancilla
                (run_liu).  One program per checkpoint.
  proq          Li et al. (OOPSLA'20): u/cx prefix plus pytket's
                ProjectorAssertionBox (run_proq).  The box is decomposed into
                plain gates and measurements and converted back to Qiskit, so
                that every method passes through the same IBM compiler.  One
                program per checkpoint.
  qmon_mutant   Optional robustness check: QMON batches rebuilt on a sample
                of mutants (see "Original vs mutant" below).

  MQT is not timed: it is a classical decision-diagram tool and never runs on
  quantum hardware, so it is not utilized here.

Shared compilation frame (identical for every method, so durations are
comparable):
  - generate_preset_pass_manager(optimization_level=2, backend, ALAP
    scheduling); level 2 is Qiskit's default preset level;
  - transpiler seeds 1, 2, 3, because layout and routing are randomized;
    part 2 reports the median over seeds;
  - barriers removed after compilation (they carry no duration).

Original vs mutant: the evaluator builds QMON batches and baseline prefixes
on the MUTANT, which differs from the original circuit in one gate.  Every
program here is built from the ORIGINAL.  --mutant-check rebuilds the QMON
batches on a random fraction of the non-output-equivalent mutants and records
their durations, which measures the size of this substitution.

What D does and does not contain:
  - D is the gate, measurement and reset time of one shot.  t_rep, t_init and
    O_job are added in part 2; backend_info() stores t_rep and t_init here.
  - Noise does not enter D.  Calibration error rates influence only the
    layout (VF2Layout / VF2PostLayout prefer low-error qubits).
  - compile_s is the classical compile time on this machine.  It is recorded
    for reference and is not part of T_run.

Usage (repository root, venv active, WSL):
    python evaluation/src/rq3_device_time_circuits.py --backends kingston --limit 2
    python evaluation/src/rq3_device_time_circuits.py --backends kingston --seeds 1 2 3

Outputs:
    evaluation/results/device_time_cache/<backend>/<circuit>.pkl   one per circuit (resume)
    evaluation/results/device_time_circuits_<backend>.csv          one row per compiled program
"""

import argparse
import contextlib
import csv
import io
import os
import pickle
import random
import statistics
import sys
import time
import traceback
import warnings
from multiprocessing import Pool
from pathlib import Path

import numpy as np

# Repository root = nearest ancestor that contains the authors' src/coverage_rq2.py.
REPO = next(p for p in Path(__file__).resolve().parents
            if (p / "src" / "coverage_rq2.py").exists())
sys.path.insert(0, str(REPO / "src"))               # import the authors' modules
warnings.filterwarnings("ignore")                   # fake-backend snapshot warnings

from qiskit import QuantumCircuit
from qiskit.transpiler import generate_preset_pass_manager   # IBM preset compiler
from qiskit.transpiler.passes import RemoveBarriers
from qiskit_ibm_runtime.fake_provider import (FakeKingston, FakeFez, FakeMarrakesh,
                                              FakeTorino, FakeSherbrooke)
from pytket.circuit import ProjectorAssertionBox             # Proq, as adopted into t|ket>
from pytket.passes import DecomposeBoxes
from pytket.extensions.qiskit import qiskit_to_tk, tk_to_qiskit

import rq3_realexec_eval as rq3      # Oracle (RQ3 plan), _prefix, _prefix_ucx, constants
from utilities import generate_monitoring_circuit
from baseline_liu import classical_assertion, superposition_assertion
from rq3_manifest import apply_manifest_slot, load_manifest
from coverage_rq2 import executable_operation_count, executable_depth
# ^ the authors' counting rules; resources_rq2_metrics.py uses the same ones,
#   so before_* counts here are comparable with resources_per_batch.csv.

BACKENDS = {"kingston": FakeKingston,     # Heron r2, 156 qubits (primary backend)
            "fez": FakeFez,               # Heron r2, 156 qubits
            "marrakesh": FakeMarrakesh,   # Heron r2, 156 qubits
            "torino": FakeTorino,         # Heron r1, 133 qubits
            "sherbrooke": FakeSherbrooke} # Eagle, 127 qubits (ECR basis)
OPT_LEVEL = 2                             # Qiskit's default preset optimization level
WORKERS = min(4, os.cpu_count() or 1)     # one benchmark circuit per worker process
OUT_DIR = Path(__file__).resolve().parents[1] / "results"     # evaluation/results/
RQ3_LIST = REPO / "inputs" / "rq3_circuits.txt"               # the 238 RQ3 circuits
FALSE_ALARM_PKL = REPO / "results" / "rq3" / "rq3_falsealarm.pkl"   # stored plan per circuit

_BACKEND = None                           # per-worker fake backend (see init_worker)
_PASS_MANAGERS = {}                       # per-worker cache: seed -> pass manager


def quiet(fn, *args, **kwargs):
    """Call fn with stdout discarded (the authors' helpers print diagnostics)."""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


def init_worker(backend_name):
    """Pool initializer.  Fake backends are not picklable, so each worker
    builds its own instance (coupling map, Target, calibration snapshot)."""
    global _BACKEND
    _BACKEND = BACKENDS[backend_name]()


def pass_manager(seed):
    """IBM preset pass manager for the worker's backend and one transpiler
    seed, built once and reused.  The same optimization level is used for
    every method.  ALAP scheduling is required: estimate_duration reads the
    schedule the scheduling stage attaches to the circuit."""
    if seed not in _PASS_MANAGERS:
        _PASS_MANAGERS[seed] = generate_preset_pass_manager(
            optimization_level=OPT_LEVEL,
            backend=_BACKEND,
            seed_transpiler=seed,
            scheduling_method="alap")
    return _PASS_MANAGERS[seed]


def backend_info(backend):
    """Backend constants that part 2 needs for T_run, stored with every cache.

    rep_delay_s      t_rep, the backend's default repetition delay (seconds);
    reset_s_median   t_init, median reset duration over qubits (seconds);
    measure_s_median median measurement duration over qubits (reference only);
    snapshot         date of the calibration snapshot behind the fake backend.
    """
    t = backend.target
    resets = [p.duration for p in t["reset"].values() if p and p.duration]
    measures = [p.duration for p in t["measure"].values() if p and p.duration]
    props = backend.properties()
    return {
        "name": backend.name,
        "num_qubits": backend.num_qubits,
        "snapshot": str(props.last_update_date.date()) if props else None,
        "rep_delay_s": getattr(backend.configuration(), "default_rep_delay", None),
        "reset_s_median": statistics.median(resets) if resets else None,
        "measure_s_median": statistics.median(measures) if measures else None,
    }


# ==========================================================================
# Compile one program and estimate its per-shot duration D.
# ==========================================================================
ROUTING_PASSES = ("SabreLayout", "SabreSwap", "BasicSwap", "LookaheadSwap",
                  "StochasticSwap")
# ^ passes that may insert SWAPs.  SabreLayout appears because, at level 2,
#   it routes the circuit while it searches for a layout.


def resource_stats(circ):
    """Resource counts under the SAME definitions as resources_rq2_metrics.py:
    operations and depth through the authors' executable_* helpers (barriers
    and delays ignored, measure and reset counted).  Gate counts cover
    unitary gates only.  Applied to each program before and after
    compilation, so the two can be compared directly."""
    ops = circ.count_ops()
    gates = [inst for inst in circ.data if inst.operation.name not in
             ("barrier", "delay", "measure", "reset", "snapshot")]
    return {
        "qubits": circ.num_qubits,
        "operations": executable_operation_count(circ),
        "depth": executable_depth(circ),
        "one_qubit_gates": sum(1 for g in gates if g.operation.num_qubits == 1),
        "two_qubit_gates": sum(1 for g in gates if g.operation.num_qubits == 2),
        "swaps": ops.get("swap", 0),          # SWAP gates as written
        "measures": ops.get("measure", 0),    # mid-circuit and terminal
        "resets": ops.get("reset", 0),        # QMON: one per monitored qubit read
    }


def compile_and_time(circuit, seed):
    """Transpile `circuit` for the worker's backend with one seed.

    Returns D (duration_s, seconds per shot), the resources before and after
    compilation, the number of SWAPs inserted by routing, and the classical
    compile time.  Part 2 uses D for device time and the before/after pairs
    for the transpilation-overhead tables.

    Routing SWAPs are counted with a pass-manager callback, while they are
    still SWAP gates: the translation stage later rewrites each SWAP as three
    native two-qubit gates, after which they cannot be told apart.  The count
    is of SWAPs INSERTED; later optimization may cancel some of them.

    After compilation the circuit spans every device qubit and the scheduler
    has padded idle time with delays.  For the after_* counts, delays are
    dropped and the circuit is restricted to the physical qubits it actually
    uses; D is taken from the full scheduled circuit before that step.
    """
    before = resource_stats(circuit)
    routing = {"swaps_added": 0, "last": before["swaps"]}

    def watch(pass_, dag, **_):
        """Pass-manager callback: after each pass, add the SWAPs that a
        routing pass inserted since the previous pass."""
        now = dag.count_ops().get("swap", 0)
        if pass_.name() in ROUTING_PASSES and now > routing["last"]:
            routing["swaps_added"] += now - routing["last"]
        routing["last"] = now

    start = time.perf_counter()
    compiled = pass_manager(seed).run(circuit, callback=watch)
    compile_s = time.perf_counter() - start
    # Barriers have no duration; removing them guarantees estimate_duration
    # never needs one from the Target.
    compiled = RemoveBarriers()(compiled)
    duration = compiled.estimate_duration(_BACKEND.target, unit="s")   # D

    real = [inst for inst in compiled.data if inst.operation.name != "delay"]
    used = sorted({compiled.find_bit(q).index for inst in real for q in inst.qubits})
    slim = QuantumCircuit(len(used), compiled.num_clbits)
    index = {q: i for i, q in enumerate(used)}
    for inst in real:
        slim.append(inst.operation, [index[compiled.find_bit(q).index] for q in inst.qubits],
                    [compiled.find_bit(c).index for c in inst.clbits])
    after = resource_stats(slim)

    return {
        "duration_s": duration,
        **{f"before_{k}": v for k, v in before.items()},          # logical program
        **{f"after_{k}": v for k, v in after.items()},            # native, routed program
        "routing_swaps": routing["swaps_added"],
        "compile_s": compile_s,
    }


# ==========================================================================
# Programs RQ3 would run on hardware (one program = one run of S shots),
# each built with the same helper as the corresponding evaluator runner.
# ==========================================================================
def qmon_batches(qc, key, oracle, batches):
    """QMON: one instrumented circuit per batch, via the same
    generate_monitoring_circuit call as make_qmon_joint_ctx.  `batches` is
    the STORED plan, so these are the programs behind the stored outcomes.
    Each must respect the Qmax = 24 qubit budget."""
    out = []
    for b_id, batch in enumerate(batches):
        circ = quiet(generate_monitoring_circuit, qc, key, oracle.op_list,
                     rq3.INSTRUMENTATION_INTERNAL_QUBIT_LIMIT,
                     {"picked_nodes": set(batch["nodes"])})
        assert circ.num_qubits <= oracle.qmax, (key, b_id, circ.num_qubits)
        out.append((b_id, circ))
    return out


def statistical_circuit(qc, gate):
    """Huang-Martonosi (run_statistical): the prefix up to and including
    `gate` (rq3._prefix drops non-unitary operations), then measure_all.
    Independent of the monitored qubit, so one program per gate index."""
    pre = rq3._prefix(qc, gate)
    pre.measure_all()
    return pre


def liu_circuit(qc, node, oracle):
    """Liu-Byrd-Zhou (run_liu): the prefix plus the authors' assertion on the
    checkpoint qubit.  A deterministic expected value (p1 within
    DETERMINISTIC_EPS of 0 or 1) gets the classical assertion; otherwise the
    arbitrary-superposition ancilla sandwich with the oracle's Bloch angles.

    Note: run_liu skips the execution when the assertion builder returns
    False.  That return value is not checked here, so such a checkpoint would
    still be timed."""
    gate, qubit = node
    pre = rq3._prefix(qc, gate)
    if oracle.deterministic(node):
        classical_assertion(pre, [pre.qubits[qubit]], 0 if oracle.p1e[node] < 0.5 else 1)
    else:
        theta, phi = oracle.liu_params(node)
        superposition_assertion(pre, [pre.qubits[qubit]],
                                {pre.qubits[qubit]: (theta, phi)}, 1)
    return pre


def proq_circuit(qc, node, oracle):
    """Proq (run_proq): the u/cx prefix plus pytket's ProjectorAssertionBox
    for the rank-1 projector onto the oracle's expected node state.

    run_proq compiles the box with pytket's AerBackend at optimisation_level=0
    for simulation.  For hardware timing, DecomposeBoxes instead expands the
    box into the gates and measurements pytket would run, and tk_to_qiskit
    hands the result to the same IBM compiler as every other method."""
    gate, qubit = node
    amps = oracle.amps[node]
    projector = np.outer(amps, amps.conj())                       # P = |psi><psi|
    tkc = qiskit_to_tk(rq3._prefix_ucx(qc, gate))
    tkc.add_assertion(ProjectorAssertionBox(projector), [qubit], name=f"n{gate}_q{qubit}")
    DecomposeBoxes().apply(tkc)
    return tk_to_qiskit(tkc)


# ==========================================================================
# Per-circuit cache, stored-plan check, and the worker for one circuit.
# ==========================================================================
def cache_file(backend_name, key):
    return OUT_DIR / "device_time_cache" / backend_name / (key + ".pkl")


def load_cached(backend_name, key):
    """Cached result for one circuit, or None if it is missing or recorded a
    whole-circuit failure (both are retried on the next run)."""
    path = cache_file(backend_name, key)
    if not path.exists():
        return None
    with path.open("rb") as f:
        result = pickle.load(f)
    return None if "error" in result else result


_MUTATION_LIST = None


def mutation_list():
    """The authors' fixed mutation list (3,570 slots), loaded once per worker.

    verify_runtime=False: the list stores checksums of the authors' exact
    package versions, and any difference (e.g. a patch release) rejects the
    whole file.  Correctness is still checked per mutant: apply_manifest_slot
    compares the rebuilt mutant's hash with the stored one and raises on any
    mismatch."""
    global _MUTATION_LIST
    if _MUTATION_LIST is None:
        _MUTATION_LIST = load_manifest(verify_runtime=False)
    return _MUTATION_LIST


DESCRIPTION_FIELDS = {"grouped_monitor_channel", "final_read_policy", "coverage_scope"}
# ^ plain-English descriptions stored inside the plan.  The authors reworded
#   one of them ("production selector" -> "the implemented selector") after
#   the stored run, so the plan hash differs for every circuit although the
#   plan itself is unchanged.  These fields are therefore not compared.


def same_plan(stored, recomputed, key):
    """Check the recomputed RQ3 plan against the stored one.

    Mirrors the authors' _check_plan_equivalent, with the description fields
    above also ignored: every substantive field must agree, and the batches
    may differ only as a regrouping of the same checkpoints into the same
    number of batches (the batch MILP can return an alternative optimum).
    Raises on a real difference.  Returns True if the batches were
    regrouped, False if the plans are identical."""
    ignore = DESCRIPTION_FIELDS | {"batches", "plan_sha256"}
    for field in sorted((set(stored) | set(recomputed)) - ignore):
        if stored.get(field) != recomputed.get(field):
            raise ValueError(f"{key}: plan field {field!r} differs from the stored plan")
    s, r = stored["batches"], recomputed["batches"]
    if s == r:
        return False
    if len(s) != len(r) or (sorted(g for b in s for g in b["nodes"])
                            != sorted(g for b in r for g in b["nodes"])):
        raise ValueError(f"{key}: different batch count or checkpoint set than stored")
    return True


def process_circuit(job):
    """Build, compile and time every RQ3 program for one benchmark circuit,
    then write the result to its cache file.

    job = (key, backend_name, seeds, stored_plan, mutant_fraction).

    The Oracle is recomputed because the stored records do not carry what the
    builders need (op_list, checkpoint list, causal cones, expected node
    states).  Its plan is checked against the stored one, and the STORED
    batches are the ones timed.

    Failures are isolated at three levels: a failed compile of one program is
    logged in `failures` and the remaining programs continue; a failed mutant
    check never discards the circuit's other timings; a failure of the whole
    circuit is cached as {"error": ...} and retried on the next run.  The
    cache file is written atomically (temporary file, then rename)."""
    key, backend_name, seeds, stored_plan, mutant_fraction = job
    rows, failures = [], []

    def time_it(kind, label, circuit, seed_list):
        """Compile and time one program for each seed: one row per seed."""
        for seed in seed_list:
            try:
                rows.append({"kind": kind, "label": label, "seed": seed,
                             **compile_and_time(circuit, seed)})
            except Exception as error:
                failures.append({"kind": kind, "label": label, "seed": seed,
                                 "error": f"{type(error).__name__}: {error}"[:300]})

    try:
        oracle = quiet(rq3.Oracle, key)                           # Qmax = 24 plan
        qc = oracle.qc
        # The stored RQ3 run is the reference: time the plan the pkl ran.
        regrouped = same_plan(stored_plan, oracle.qmon_plan, key)
        batches = stored_plan["batches"]
        batch_of = {g: b["batch"] for b in batches for g in b["nodes"]}   # gate -> batch
        time_it("original", None, qc, seeds)
        for b_id, circ in qmon_batches(qc, key, oracle, batches):
            time_it("qmon", b_id, circ, seeds)
        for gate in sorted({g for g, _ in oracle.nodes}):         # one per distinct gate
            time_it("statistical", gate, statistical_circuit(qc, gate), seeds)
        for node in oracle.nodes:                                 # one per checkpoint
            time_it("liu", node, liu_circuit(qc, node, oracle), seeds)
            try:
                circ = proq_circuit(qc, node, oracle)
            except Exception as error:                            # pytket build/conversion
                failures.append({"kind": "proq", "label": node, "seed": None,
                                 "error": f"build: {type(error).__name__}: {error}"[:300]})
                continue
            time_it("proq", node, circ, seeds)

        # Mutant check: how much does building the QMON batches on the mutant
        # (as the evaluator does) change D?  A deterministic random fraction of
        # the non-output-equivalent mutants, QMON batches only, first seed only.
        try:
            rng = random.Random(key)                              # same picks on every rerun
            for slot in rq3.canonical_mutation_slots(key, mutation_list()):
                if slot["output_equivalent"] or rng.random() >= mutant_fraction:
                    continue
                mqc = apply_manifest_slot(qc, slot)               # hash-checked mutant
                for b_id, circ in qmon_batches(mqc, key, oracle, batches):
                    time_it("qmon_mutant", (slot["slot_id"], b_id), circ, seeds[:1])
        except Exception as error:
            failures.append({"kind": "qmon_mutant", "label": None, "seed": None,
                             "error": f"{type(error).__name__}: {error}"[:300]})

        result = {
            "circuit": key, "backend": backend_info(_BACKEND), "seeds": list(seeds),
            "opt_level": OPT_LEVEL,
            "K": oracle.K, "K_qmon": oracle.K_qmon, "B": oracle.B,
            "nodes": [tuple(n) for n in oracle.nodes],            # baselines' scan order
            "lastgate": [tuple(n) for n in oracle.lastgate],      # QMON final reads (batch 0)
            "batch_nodes": [list(b["nodes"]) for b in batches],
            "batch_of": batch_of,
            "plan_sha256": stored_plan["plan_sha256"],            # the plan that was timed
            "plan_regrouped": regrouped,                          # recomputed plan regrouped;
                                                                  # stored plan was timed
            "rows": rows, "failures": failures,
        }
    except Exception as error:
        result = {"error": f"{type(error).__name__}: {error}",
                  "traceback": traceback.format_exc()}
    path = cache_file(backend_name, key)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        pickle.dump(result, f)
    os.replace(tmp, path)
    return key, "error" in result


# ==========================================================================
# CLI
# ==========================================================================
def main():
    """For each requested backend: time every RQ3 circuit not yet cached
    (resumable), then write one CSV row per compiled program and seed.

    --backends      fake backends to use (default: kingston)
    --seeds         transpiler seeds (default: 1 2 3)
    --limit         first N circuits only (testing)
    --mutant-check  fraction of non-equivalent mutants rechecked (default 0.05)
    --workers       worker processes (default: min(4, CPU count))
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--backends", nargs="+", default=["kingston"], choices=list(BACKENDS))
    parser.add_argument("--seeds", nargs="+", type=int, default=[1, 2, 3])
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--mutant-check", type=float, default=0.05)
    parser.add_argument("--workers", type=int, default=WORKERS)
    args = parser.parse_args()

    keys = [line.strip() + ".qasm" for line in RQ3_LIST.read_text().splitlines()
            if line.strip()]
    keys = keys[:args.limit] if args.limit else keys
    with FALSE_ALARM_PKL.open("rb") as f:     # one record per circuit, each with its plan
        stored_plans = {r["circuit"]: r["qmon_plan"] for r in pickle.load(f)["records"]}

    for backend_name in args.backends:
        (OUT_DIR / "device_time_cache" / backend_name).mkdir(parents=True, exist_ok=True)
        todo = [k for k in keys if load_cached(backend_name, k) is None]   # resume
        print(f"{backend_name}: {len(keys) - len(todo)} done, {len(todo)} to go, "
              f"{args.workers} workers", flush=True)
        jobs = [(k, backend_name, args.seeds, stored_plans[k], args.mutant_check)
                for k in todo]
        # maxtasksperchild: recycle workers periodically to bound memory growth.
        with Pool(args.workers, initializer=init_worker, initargs=(backend_name,),
                  maxtasksperchild=10) as pool:
            for n, (key, failed) in enumerate(pool.imap_unordered(process_circuit, jobs), 1):
                print(f"[{n}/{len(todo)}] {key}{'  ERROR' if failed else ''}", flush=True)

        # ---- One CSV row per compiled program and seed ----------------------
        out_rows, n_fail, broken = [], 0, []
        for key in keys:
            result = load_cached(backend_name, key)
            if result is None:
                broken.append(key)
                continue
            n_fail += len(result["failures"])
            for row in result["rows"]:
                out_rows.append({"backend": backend_name, "circuit": key,
                                 **{**row, "label": repr(row["label"])}})
        if out_rows:
            path = OUT_DIR / f"device_time_circuits_{backend_name}.csv"
            with path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(out_rows[0]))
                writer.writeheader()
                writer.writerows(out_rows)
            print(f"wrote {len(out_rows)} rows to {path}")
        print(f"{n_fail} circuit builds/compiles failed (listed in each cache's 'failures')")
        if broken:
            print(f"{len(broken)} circuits failed entirely; rerun to retry: {broken[:5]} ...")


if __name__ == "__main__":
    main()