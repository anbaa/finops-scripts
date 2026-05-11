import argparse
import boto3
import json
import sys
import time
from datetime import datetime


def create_snapshot(ec2_client, volume_id, dry_run):
    """Create a snapshot of the volume before deletion. Returns snapshot_id."""
    snapshot = ec2_client.create_snapshot(
        VolumeId    = volume_id,
        Description = f"FinOps pre-deletion snapshot of {volume_id} at {datetime.utcnow().isoformat()}",
        TagSpecifications=[{
            "ResourceType": "snapshot",
            "Tags": [
                {"Key": "CreatedBy",        "Value": "finops-remediation"},
                {"Key": "SourceVolumeId",   "Value": volume_id},
                {"Key": "Purpose",          "Value": "pre-deletion-backup"},
            ],
        }],
        DryRun=dry_run,
    )
    return snapshot["SnapshotId"]


def wait_for_snapshot(ec2_client, snapshot_id, timeout=600):
    """Poll until snapshot is completed or timeout (seconds)."""
    elapsed = 0
    interval = 15
    while elapsed < timeout:
        resp = ec2_client.describe_snapshots(SnapshotIds=[snapshot_id])
        state = resp["Snapshots"][0]["State"]
        progress = resp["Snapshots"][0].get("Progress", "")
        print(json.dumps({"snapshot_id": snapshot_id, "state": state, "progress": progress}))
        if state == "completed":
            return True
        if state == "error":
            return False
        time.sleep(interval)
        elapsed += interval
    return False


def detach_volume(ec2_client, volume_id):
    """Force-detach the volume if it is still attached."""
    ec2_client.detach_volume(VolumeId=volume_id, Force=True)
    for _ in range(12):
        resp = ec2_client.describe_volumes(VolumeIds=[volume_id])
        state = resp["Volumes"][0]["State"]
        if state == "available":
            return True
        time.sleep(5)
    return False


def main():
    parser = argparse.ArgumentParser(description="Remediate idle EBS volume by snapshotting and deleting it")
    parser.add_argument("--resource-id", required=True,            help="EBS Volume ID (vol-xxxxxxxxxxxxxxxxx)")
    parser.add_argument("--region",      default="ap-southeast-2", help="AWS region")
    parser.add_argument("--account",     default="627966801039",   help="AWS account ID")
    parser.add_argument("--dry-run",     action="store_true",       help="Simulate actions without making changes")
    args = parser.parse_args()

    volume_id = args.resource_id
    ec2       = boto3.client("ec2", region_name=args.region)

    if args.dry_run:
        print(json.dumps({
            "dry_run":     True,
            "resource_id": volume_id,
            "action":      "snapshot_and_delete_volume",
            "result":      "would execute",
        }))
        sys.exit(0)

    try:
        resp    = ec2.describe_volumes(VolumeIds=[volume_id])
        volume  = resp["Volumes"][0]
        state   = volume["State"]
        print(json.dumps({"step": "describe", "volume_id": volume_id, "state": state}))

        print(json.dumps({"step": "creating_snapshot", "volume_id": volume_id}))
        snapshot_id = create_snapshot(ec2, volume_id, dry_run=False)
        print(json.dumps({"step": "snapshot_created", "snapshot_id": snapshot_id}))

        completed = wait_for_snapshot(ec2, snapshot_id, timeout=600)
        if not completed:
            raise RuntimeError(f"Snapshot {snapshot_id} did not complete in time or errored.")

        if state == "in-use":
            print(json.dumps({"step": "detaching_volume", "volume_id": volume_id}))
            detached = detach_volume(ec2, volume_id)
            if not detached:
                raise RuntimeError(f"Volume {volume_id} could not be detached before deletion.")
            print(json.dumps({"step": "volume_detached", "volume_id": volume_id}))

        ec2.delete_volume(VolumeId=volume_id)
        print(json.dumps({
            "dry_run":      False,
            "resource_id":  volume_id,
            "action":       "snapshot_and_delete_volume",
            "snapshot_id":  snapshot_id,
            "result":       "success",
        }))
        sys.exit(0)

    except Exception as e:
        print(json.dumps({
            "dry_run":     False,
            "resource_id": volume_id,
            "action":      "snapshot_and_delete_volume",
            "result":      "failed",
            "error":       str(e),
        }))
        sys.exit(1)


if __name__ == "__main__":
    main()
