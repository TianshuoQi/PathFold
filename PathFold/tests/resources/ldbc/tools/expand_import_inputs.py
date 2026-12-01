import sys
import os
import glob

template_file = sys.argv[1]
sf = sys.argv[2]

with open(template_file, 'r') as f:
    lines = f.readlines()

# Step 1: extract loading_config.data_source.location
location = None
for line in lines:
    stripped = line.strip()
    if stripped.startswith('location:'):
        location = stripped.split(':', 1)[1].strip()
        break

if not location:
    print("ERROR: could not find location in template")
    sys.exit(1)

location = location.rstrip('/')
print(f"base location: {location}")

# Step 2: expand *.csv in all inputs lists
output_lines = []
i = 0
while i < len(lines):
    line = lines[i]
    stripped = line.strip()

    if stripped.startswith('inputs:'):
        output_lines.append(line)
        inputs_indent = len(line) - len(line.lstrip())
        item_indent = inputs_indent + 2  # list items are indented 2 more spaces
        i += 1

        while i < len(lines):
            item_line = lines[i]
            item_stripped = item_line.strip()
            item_indent_actual = len(item_line) - len(item_line.lstrip())

            # Empty line -- keep and continue
            if item_stripped == '':
                output_lines.append(item_line)
                i += 1
                continue

            # Line is at same or lower indent than "inputs:" -- end of list
            if item_indent_actual <= inputs_indent:
                break

            # Must be a list item: "- something"
            if not item_stripped.startswith('- '):
                output_lines.append(item_line)
                i += 1
                continue

            pattern = item_stripped[2:].strip()  # remove "- "

            if '*.csv' in pattern:
                relative_dir = os.path.dirname(pattern)
                glob_path = os.path.join(location, relative_dir, '*.csv')
                csv_files = sorted(glob.glob(glob_path))

                if csv_files:
                    for cf in csv_files:
                        rel_path = os.path.join(relative_dir, os.path.basename(cf))
                        output_lines.append(' ' * item_indent + '- ' + rel_path + '\n')
                else:
                    print(f"WARNING: no files match {glob_path}, keeping original")
                    output_lines.append(item_line)
            else:
                output_lines.append(item_line)

            i += 1
    else:
        output_lines.append(line)
        i += 1

# Step 3: write output
output_file = f'import-bi-{sf}.yaml'
with open(output_file, 'w') as f:
    f.writelines(output_lines)

print(f"written to {output_file}")
