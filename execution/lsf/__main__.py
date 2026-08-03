"""python -m zta.execution.lsf spectre --netlist ... --out metrics.json"""

from zta.execution.lsf.runners import spectre_job_main

if __name__ == "__main__":
    raise SystemExit(spectre_job_main())
