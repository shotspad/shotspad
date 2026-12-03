#!/usr/bin/env python3
"""Run the IBM Quantum job that fills a pool, and keep its slices private.

One job: 16 qubits, a Hadamard on each, measure all, N shots (a multiple of 16)
on real IBM hardware. Every 16 shots are one slice, one future mint (RULE.md).

Before submitting, a fresh finalized Solana blockhash is put into the circuit's
metadata (part of the job input, fixed once submitted) and into the job tags
(searchable, but editable later with update_tags). It shows the job was not
submitted before that block. The job ID is stored the moment IBM returns it.
Nothing is ever overwritten.

Usage:
    .venv/bin/python quantum/pool.py run-job --shots 65536 [--backend NAME] [--blockhash-network mainnet]
    .venv/bin/python quantum/pool.py fetch-job JOB_ID       resume an interrupted run-job
    .venv/bin/python quantum/pool.py show-job JOB_ID        what IBM reports: tags, metadata, status
    .venv/bin/python quantum/pool.py dry-job --shots 4096   local simulator, test pools only, no network
    .venv/bin/python quantum/pool.py status
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qp import config, db as pooldb, rpc  # noqa: E402
import rule  # noqa: E402  (verify/rule.py, put on sys.path by qp.config)


def build_circuit(metadata: dict):
    from qiskit import QuantumCircuit

    circuit = QuantumCircuit(rule.N_QUBITS, metadata=metadata)
    circuit.h(range(rule.N_QUBITS))
    circuit.measure_all()
    return circuit


def require_real_hardware(backend) -> None:
    name = backend.name.lower()
    if getattr(backend.configuration(), "simulator", False) or any(w in name for w in ("simulator", "fake", "aer")):
        raise SystemExit(f"Refusing backend {backend.name}: not real quantum hardware.")


def service():
    from qiskit_ibm_runtime import QiskitRuntimeService

    token = os.environ.get("IBM_QUANTUM_TOKEN")
    key_file = os.path.join(config.PRIVATE, "ibm-token")
    if not token and os.path.exists(key_file):
        with open(key_file) as fh:
            token = fh.read().strip()
    if not token:
        raise SystemExit("Set IBM_QUANTUM_TOKEN or put the key in private/ibm-token (mode 0600).")
    try:
        return QiskitRuntimeService(channel="ibm_quantum_platform", token=token,
                                    instance=os.environ.get("IBM_QUANTUM_INSTANCE"))
    except Exception as exc:  # never echo the token
        raise SystemExit(f"Could not connect to IBM Quantum: {type(exc).__name__}")


def check_shots(shots: int) -> None:
    if shots < rule.SHOTS_PER_SLICE or shots % rule.SHOTS_PER_SLICE:
        raise SystemExit(f"--shots must be a positive multiple of {rule.SHOTS_PER_SLICE}")


def store(db, job_id: str, bitstrings: list[str]) -> int:
    """Save IBM's raw output privately and split it into slices."""
    pieces = rule.slices(bitstrings)
    for piece in pieces:
        rule.check_bitstrings(piece)
    if db.execute("SELECT 1 FROM slots WHERE job_id = ? LIMIT 1", (job_id,)).fetchone():
        raise SystemExit(f"{job_id} already has slices. Results are never overwritten.")
    config.write_private(os.path.join(config.PRIVATE, f"job_{job_id}.json"),
                         json.dumps({"job_id": job_id, "bitstrings": bitstrings}))
    db.executemany("INSERT INTO slots (job_id, slice_index, bitstrings) VALUES (?, ?, ?)",
                   ((job_id, k, json.dumps(s)) for k, s in enumerate(pieces)))
    db.execute("UPDATE jobs SET status = 'stored', finished_utc = ? WHERE job_id = ?", (pooldb.now(), job_id))
    db.commit()
    return len(pieces)


def run_job(args) -> None:
    from qiskit.transpiler import generate_preset_pass_manager
    from qiskit_ibm_runtime import SamplerV2

    check_shots(args.shots)
    db = pooldb.connect()
    blockhash, slot = rpc.latest_blockhash(args.blockhash_network)
    svc = service()
    backend = svc.backend(args.backend) if args.backend else svc.least_busy(
        min_num_qubits=rule.N_QUBITS, operational=True, simulator=False)
    require_real_hardware(backend)
    metadata = {"rule": config.RULE_TAG, "solana_blockhash": blockhash, "solana_slot": slot,
                "solana_network": args.blockhash_network}
    circuit = generate_preset_pass_manager(optimization_level=1, backend=backend).run(build_circuit(metadata))
    if circuit.metadata.get("solana_blockhash") != blockhash:  # the transpiler must keep it
        circuit.metadata = dict(metadata)
    sampler = SamplerV2(mode=backend)
    sampler.options.environment.job_tags = [config.RULE_TAG, f"solana-blockhash:{blockhash}", f"solana-slot:{slot}"]
    job = sampler.run([circuit], shots=args.shots)
    job_id = job.job_id()
    db.execute("INSERT INTO jobs (job_id, backend, shots, dry_run, blockhash, blockhash_network, submitted_utc, status)"
               " VALUES (?, ?, ?, 0, ?, ?, ?, 'submitted')",
               (job_id, backend.name, args.shots, blockhash, args.blockhash_network, pooldb.now()))
    db.commit()
    print(f"Job ID      : {job_id} on {backend.name}, {args.shots} shots")
    print(f"Blockhash   : {blockhash} (slot {slot}, {args.blockhash_network})")
    if args.submit_memo:
        # the submit memo goes out while the job is still queued at IBM
        import importlib.util
        spec = importlib.util.spec_from_file_location("qseal", os.path.join(config.ROOT, "seal", "seal.py"))
        qseal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qseal)
        try:
            qseal.cmd_submit(argparse.Namespace(job_id=job_id, network=args.submit_memo))
        except SystemExit as exc:  # never lose the job over a memo problem
            print(f"Submit memo : NOT SENT ({exc}). Send it now: seal/seal.py submit {job_id} --network {args.submit_memo}")
    else:
        print(f"Next, now   : python3 seal/seal.py submit {job_id} --network <devnet|mainnet>")
    print(f"If interrupted: quantum/pool.py fetch-job {job_id}")
    collect(db, job)


def collect(db, job) -> None:
    result = job.result()
    count = store(db, job.job_id(), list(result[0].data.meas.get_bitstrings()))
    print(f"Stored      : {count} slices (private). Next: seal the pool before any coin uses it.")


def fetch_job(args) -> None:
    db = pooldb.connect()
    pooldb.job(db, args.job_id)
    job = service().job(args.job_id)
    if job.backend() is not None:
        require_real_hardware(job.backend())
    collect(db, job)


def show_job(args) -> None:
    """Print what IBM itself reports for a job: used to check that tags and metadata are visible to others."""
    job = service().job(args.job_id)
    out = {"job_id": job.job_id(), "status": str(job.status()), "backend": job.backend().name if job.backend() else None,
           "tags": job.tags, "creation_date": str(job.creation_date)}
    try:
        out["circuit_metadata"] = job.inputs["pubs"][0][0].metadata
    except Exception as exc:
        out["circuit_metadata"] = f"not readable: {type(exc).__name__}"
    print(json.dumps(out, indent=2, default=str))


def dry_job(args) -> None:
    from qiskit.primitives import StatevectorSampler

    check_shots(args.shots)
    db = pooldb.connect()
    job_id = f"dryrun-{pooldb.now()[:19].replace(':', '').replace('-', '')}"
    circuit = build_circuit({"rule": config.RULE_TAG, "solana_blockhash": None, "dry_run": True})
    db.execute("INSERT INTO jobs (job_id, backend, shots, dry_run, submitted_utc, status)"
               " VALUES (?, 'LOCAL_SIMULATOR_DRY_RUN', ?, 1, ?, 'submitted')", (job_id, args.shots, pooldb.now()))
    db.commit()
    bits = list(StatevectorSampler().run([circuit], shots=args.shots).result()[0].data.meas.get_bitstrings())
    print(f"Stored      : {store(db, job_id, bits)} dry-run slices in {job_id}. Never launch these on mainnet.")


def status(_args) -> None:
    db = pooldb.connect()
    jobs = db.execute("SELECT * FROM jobs ORDER BY submitted_utc").fetchall()
    if not jobs:
        print("Pool is empty.")
    for j in jobs:
        counts = dict(db.execute("SELECT status, COUNT(*) FROM slots WHERE job_id = ? GROUP BY status",
                                 (j["job_id"],)).fetchall())
        print(f"{j['job_id']:28} {j['backend']:26} {'DRY ' if j['dry_run'] else ''}{j['status']:9} "
              f"slots {counts}")
        print(f"{'':28} submit memo {j['submit_memo'] or '-'} | root {j['merkle_root'] or '-'} | "
              f"seal {j['seal_sig'] or 'NOT SEALED'} | drand round {j['drand_round'] or '-'}"
              f"{' (value fetched)' if j['drand_randomness'] else ''}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run-job")
    run.add_argument("--shots", type=int, required=True)
    run.add_argument("--backend")
    run.add_argument("--blockhash-network", choices=["mainnet", "devnet"], default="mainnet")
    run.add_argument("--submit-memo", choices=["mainnet", "devnet"], help="send the submit memo right after submission")
    for name in ("fetch-job", "show-job"):
        sub.add_parser(name).add_argument("job_id")
    sub.add_parser("dry-job").add_argument("--shots", type=int, default=4096)
    sub.add_parser("status")
    args = parser.parse_args()
    {"run-job": run_job, "fetch-job": fetch_job, "show-job": show_job, "dry-job": dry_job,
     "status": status}[args.command](args)


if __name__ == "__main__":
    main()
