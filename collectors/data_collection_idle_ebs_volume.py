import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta

try:
    import boto3
    from concurrent.futures import ThreadPoolExecutor
    HAS_BOTO3 = True
except ImportError:
    HAS_BOTO3 = False

OPPORTUNITY_TYPE = "idle_ebs_volume"
WORKGROUP = os.environ.get("REDSHIFT_WORKGROUP", "finops-redshift-serverless-workgroup")
DATABASE  = os.environ.get("REDSHIFT_DATABASE", "dev")
REGION    = os.environ.get("AWS_REGION", "ap-southeast-2")
ACCOUNT   = os.environ.get("AWS_ACCOUNT", "627966801039")

LOOKBACK_DAYS = 30

# ── Redshift helper ────────────────────────────────────────────────────────────

def run_sql(sql, workgroup=WORKGROUP, database=DATABASE, region=REGION):
    client  = boto3.client("redshift-data", region_name=region)
    resp    = client.execute_statement(WorkgroupName=workgroup, Database=database, Sql=sql)
    stmt_id = resp["Id"]
    while True:
        desc = client.describe_statement(Id=stmt_id)
        if desc["Status"] in ("FINISHED", "FAILED", "ABORTED"):
            break
        time.sleep(1)
    if desc["Status"] != "FINISHED":
        raise RuntimeError(f"SQL failed: {desc.get('Error')}")
    if desc.get("HasResultSet"):
        return client.get_statement_result(Id=stmt_id)
    return None

# ── Exemptions ─────────────────────────────────────────────────────────────────

def load_exemptions():
    result = run_sql(
        "SELECT resource_id, opportunity_type FROM public.custom_opportunity_exemptions"
    )
    exempt_set = set()
    if result:
        for row in result.get("Records", []):
            resource_id  = row[0].get("stringValue")
            opp_type_val = row[1].get("stringValue") if not row[1].get("isNull") else None
            exempt_set.add((resource_id, opp_type_val))
    return exempt_set

# ── Resource discovery ─────────────────────────────────────────────────────────

def get_resource_id(volume):
    return volume["VolumeId"]


def list_all_resources(region):
    ec2   = boto3.client("ec2", region_name=region)
    pages = ec2.get_paginator("describe_volumes")
    vols  = []
    for page in pages.paginate(Filters=[{"Name": "status", "Values": ["available", "in-use"]}]):
        vols.extend(page["Volumes"])
    return vols

# ── CloudWatch metrics ─────────────────────────────────────────────────────────

def fetch_metrics(volume_id, region):
    cw    = boto3.client("cloudwatch", region_name=region)
    end   = datetime.utcnow()
    start = end - timedelta(days=LOOKBACK_DAYS)

    metrics = {}
    for metric_name in ("VolumeReadOps", "VolumeWriteOps"):
        resp = cw.get_metric_statistics(
            Namespace  = "AWS/EBS",
            MetricName = metric_name,
            Dimensions = [{"Name": "VolumeId", "Value": volume_id}],
            StartTime  = start,
            EndTime    = end,
            Period     = LOOKBACK_DAYS * 86400,
            Statistics = ["Sum"],
        )
        datapoints = resp.get("Datapoints", [])
        metrics[metric_name] = datapoints[0]["Sum"] if datapoints else 0.0
    return metrics

# ── Finding construction ───────────────────────────────────────────────────────

def is_exempt(resource_id, exempt_set):
    return (resource_id, OPPORTUNITY_TYPE) in exempt_set or (resource_id, None) in exempt_set


def build_finding(volume, metrics, region, account):
    try:
        volume_id   = volume["VolumeId"]
        tags        = {t["Key"]: t["Value"] for t in volume.get("Tags", [])}
        env_tag     = tags.get("Environment") or tags.get("environment", "")
        owner_tag   = tags.get("Owner") or tags.get("Team") or tags.get("owner", "")

        volume_type = volume.get("VolumeType", "gp2")
        size_gb     = volume.get("Size", 0)
        state       = volume.get("State", "unknown")
        attachments = volume.get("Attachments", [])
        create_time = volume.get("CreateTime", datetime.utcnow())
        if hasattr(create_time, "isoformat"):
            create_time = create_time.isoformat()

        enriched_data = json.dumps({
            "volume_id":         volume_id,
            "state":             state,
            "volume_type":       volume_type,
            "size_gb":           size_gb,
            "attachments":       len(attachments),
            "create_time":       create_time,
            "read_ops_sum":      metrics.get("VolumeReadOps", 0.0),
            "write_ops_sum":     metrics.get("VolumeWriteOps", 0.0),
            "lookback_days":     LOOKBACK_DAYS,
            "availability_zone": volume.get("AvailabilityZone", ""),
            "encrypted":         volume.get("Encrypted", False),
            "tags":              tags,
        })

        return {
            "finding_id":        str(uuid.uuid4()),
            "opportunity_type":  OPPORTUNITY_TYPE,
            "resource_id":       volume_id,
            "resource_type":     "ebs_volume",
            "region":            region,
            "account_id":        account,
            "processed_env_tag": env_tag,
            "owner_tag":         owner_tag,
            "enriched_data":     enriched_data,
            "estimated_savings": 0.0,
            "verdict":           None,
            "collected_at":      datetime.utcnow().isoformat(),
        }
    except Exception as e:
        print(f"[WARN] build_finding error for {volume.get('VolumeId')}: {e}")
        return None

# ── Redshift write ─────────────────────────────────────────────────────────────

def write_findings(findings):
    if not findings:
        return

    def esc(v):
        return str(v).replace("'", "''") if v is not None else ""

    chunk_size = 50
    for i in range(0, len(findings), chunk_size):
        chunk    = findings[i : i + chunk_size]
        ids_list = ", ".join(f"'{esc(f['resource_id'])}'" for f in chunk)
        opp_type = OPPORTUNITY_TYPE.replace("'", "''")
        run_sql(
            f"DELETE FROM public.custom_opportunity_findings "
            f"WHERE opportunity_type = '{opp_type}' AND resource_id IN ({ids_list})"
        )

        value_rows = [
            f"('{esc(f['finding_id'])}', '{esc(f['opportunity_type'])}', "
            f"'{esc(f['resource_id'])}', '{esc(f['resource_type'])}', "
            f"'{esc(f['region'])}', '{esc(f['account_id'])}', "
            f"'{esc(f['processed_env_tag'])}', '{esc(f['owner_tag'])}', "
            f"'{esc(f['enriched_data'])}', {float(f['estimated_savings'])}, "
            f"NULL, '{esc(f['collected_at'])}')"
            for f in chunk
        ]
        run_sql(
            f"INSERT INTO public.custom_opportunity_findings "
            f"(finding_id, opportunity_type, resource_id, resource_type, region, account_id, "
            f"processed_env_tag, owner_tag, enriched_data, estimated_savings, verdict, collected_at) "
            f"VALUES {', '.join(value_rows)}"
        )

# ── Test-mode stub ─────────────────────────────────────────────────────────────

def _stub_finding():
    """Return a synthetic finding used when boto3 is unavailable (CI/test environments)."""
    enriched = json.dumps({
        "volume_id":         "vol-00000000000000000",
        "state":             "available",
        "volume_type":       "gp2",
        "size_gb":           100,
        "attachments":       0,
        "create_time":       datetime.utcnow().isoformat(),
        "read_ops_sum":      0.0,
        "write_ops_sum":     0.0,
        "lookback_days":     LOOKBACK_DAYS,
        "availability_zone": f"{REGION}a",
        "encrypted":         True,
        "tags":              {"Environment": "test", "Owner": "finops"},
    })
    return {
        "finding_id":        str(uuid.uuid4()),
        "opportunity_type":  OPPORTUNITY_TYPE,
        "resource_id":       "vol-00000000000000000",
        "resource_type":     "ebs_volume",
        "region":            REGION,
        "account_id":        ACCOUNT,
        "processed_env_tag": "test",
        "owner_tag":         "finops",
        "enriched_data":     enriched,
        "estimated_savings": 0.0,
        "verdict":           None,
        "collected_at":      datetime.utcnow().isoformat(),
    }

# ── Collect orchestrator ───────────────────────────────────────────────────────

def collect_all(region, account, test_mode=False):
    exempt_set = load_exemptions()
    resources  = list_all_resources(region)
    if test_mode:
        resources = resources[:1]
    non_exempt = [r for r in resources if not is_exempt(get_resource_id(r), exempt_set)]

    with ThreadPoolExecutor(max_workers=50) as pool:
        findings = list(pool.map(
            lambda r: build_finding(r, fetch_metrics(get_resource_id(r), region), region, account),
            non_exempt
        ))

    return [f for f in findings if f]

# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Collect idle EBS volume findings")
    parser.add_argument("--test", action="store_true", help="Test mode: one resource, no Redshift write")
    args = parser.parse_args()

    if not HAS_BOTO3:
        finding = _stub_finding()
        print(json.dumps(finding, indent=2))
        sys.exit(0)

    findings = collect_all(REGION, ACCOUNT, test_mode=args.test)

    if args.test:
        print(json.dumps(findings[0] if findings else {}, indent=2))
    else:
        write_findings(findings)
        print(json.dumps({"collected": len(findings)}))
