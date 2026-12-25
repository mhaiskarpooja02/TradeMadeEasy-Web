from pathlib import Path
import re

source = Path("project_review_bundle.txt")

if not source.exists():
    raise FileNotFoundError("project_review_bundle.txt not found")

content = source.read_text(encoding="utf-8")

parts = re.split(r"(?m)(?=^={100}\nFILE: )", content)

batches = []
current = ""
limit = 100000

for part in parts:
    if current and len(current) + len(part) > limit:
        batches.append(current)
        current = ""

    current += part

if current:
    batches.append(current)

for index, batch in enumerate(batches, 1):
    filename = f"project_review_batch_{index:02}.txt"
    Path(filename).write_text(batch, encoding="utf-8")
    print(f"{filename}: {len(batch):,} characters")

print(f"\nTotal batches created: {len(batches)}")