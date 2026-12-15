import argparse
import json
import os
import subprocess
import uuid

# Parse the command-line argument for the number of iterations
parser = argparse.ArgumentParser(description="Create VMs and log boot phases.")
parser.add_argument(
    "count",
    type=int,
    nargs="?",
    default=10,
    help="Number of times to run the VM boot test (default: 10)",
)
args = parser.parse_args()

# Ensure the logs directory exists
os.makedirs("logs", exist_ok=True)
log_file_path = os.path.join("logs", "boot.log")

with open(log_file_path, "a", encoding="utf-8") as log_file:
  for i in range(1, args.count + 1):
    # Generate a unique idempotency key for each iteration
    idempotency_key = f"{uuid.uuid4().hex[:8]}"

    # 1. POST request to create the VM
    post_cmd = [
        "curl",
        "-s",
        "-X",
        "POST",
        "http://localhost:8000/vms",
        "-H",
        "content-type: application/json",
        "-H",
        f"Idempotency-Key: {idempotency_key}",
        "-d",
        '{"vcpus":1,"mem_mib":256}',
    ]

    post_res = subprocess.run(
        post_cmd, capture_output=True, text=True, check=True
    )
    post_data = json.loads(post_res.stdout)

    # Extract and store the VM ID
    vm_id = post_data["id"]
    print(f"[{i}/{args.count}] Created VM: {vm_id} (Key: {idempotency_key})")

    # 2. GET request to fetch VM details
    get_cmd = ["curl", "-s", f"http://localhost:8000/vms/{vm_id}"]
    get_res = subprocess.run(
        get_cmd, capture_output=True, text=True, check=True
    )
    get_data = json.loads(get_res.stdout)

    # 3. Extract the boot phases note from the 'running' state in history
    boot_note = "No boot phases note found"
    for entry in get_data.get("history", []):
      if entry.get("state") == "running" and entry.get("note"):
        boot_note = entry["note"]
        break

    # 4. Write to logs/boot.log
    log_file.write(f"VM ID: {vm_id} | Key: {idempotency_key}\n")
    log_file.write(f"{boot_note}\n")
    log_file.write("===============\n")
