"""Source CSV for an X-fill (don't-care) v3 build.

Netlists stay exactly those of the existing source CSV (same netlist_id/circuit_id);
only the `patterns` column is regenerated from X-fill ATPG (scripts/tmax.tcl):
  1. python x_fill_source.py netlists SOURCE.csv NETLIST_DIR
  2. python tmax.py --verilog-files NETLIST_DIR --output-dir TETRAMAX_DIR
  3. python x_fill_source.py csv SOURCE.csv TETRAMAX_DIR NEW.csv
Then run_dataset_v3.sh with CSV_DATASET=NEW.csv TETRAMAX_FOLDER=TETRAMAX_DIR.
"""
import argparse
import re
from pathlib import Path

import pandas as pd

from dataset_v3 import _records


def pattern_table(path):
    """patterns.txt -> the CSV's PI/PO table (columns 0, 1; bits 0/1/X)."""
    # Wide vectors wrap onto the following lines, up to the next Time/Pattern line.
    vectors = [''.join(v.split()) for v in re.findall(
        r'(?:force_all_pis|measure_all_pos)\s*=(.*?)(?=^\s*(?:Time|Pattern)\b|\Z)', path.read_text(), re.M | re.S)]
    if not vectors or len(vectors) % 2 or any(set(v) - set('01X') for v in vectors):
        raise ValueError(f'{path}: unexpected pattern report')
    return pd.DataFrame(list(zip(vectors[0::2], vectors[1::2]))).to_string()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('stage', choices=['netlists', 'csv'])
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args(argv)
    if len(args.paths) != {'netlists': 2, 'csv': 3}[args.stage]:
        parser.error('netlists: SOURCE.csv NETLIST_DIR; csv: SOURCE.csv TETRAMAX_DIR NEW.csv')
    records = _records(args.paths[0])
    if args.stage == 'netlists':
        out = Path(args.paths[1])
        out.mkdir(parents=True)
        for record in records:
            (out / f"{record['module_name']}.v").write_text(record['netlist'] + '\n')
        return
    tetramax, output = Path(args.paths[1]), Path(args.paths[2])
    missing = unreadable = 0
    for record in records:
        path = tetramax / record['module_name'] / 'patterns.txt'
        # No usable report (sequential design, TetraMAX failure, floating 'Z' output):
        # empty patterns, so dataset_v3 rejects the circuit.
        record['patterns'] = ''
        if not path.exists():
            missing += 1
            continue
        try:
            record['patterns'] = pattern_table(path)
        except ValueError as error:
            print(f'Skipped: {error}')
            unreadable += 1
    pd.DataFrame(records).to_csv(output, index=False)
    print(f'{output}: {len(records)} circuits, {missing} without X-fill patterns, {unreadable} unreadable')


if __name__ == '__main__':
    main()
