import sys
import glob

input_dir = sys.argv[1]
new_order = sys.argv[2].split(',')  # e.g. "PostId,PersonId,creationDate"

files = glob.glob(input_dir.rstrip('/') + '/*.csv')
if not files:
    print(f"No .csv files found in {input_dir}")
    sys.exit(1)

for f in sorted(files):
    with open(f, 'r') as fin:
        header = fin.readline().strip().split('|')
        id_to_idx = {col: i for i, col in enumerate(header)}

        missing = [col for col in new_order if col not in id_to_idx]
        if missing:
            print(f"SKIP {f}: columns not found: {missing}, available: {header}")
            continue

        idxs = [id_to_idx[col] for col in new_order]
        lines = [line.strip() for line in fin if line.strip()]

    with open(f, 'w') as fout:
        fout.write('|'.join(new_order) + '\n')
        for line in lines:
            cols = line.split('|')
            reordered = [cols[i] for i in idxs]
            fout.write('|'.join(reordered) + '\n')

    print(f"{f}: {header} -> {new_order}  ({len(lines)} rows)")

print("done")
