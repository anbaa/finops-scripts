import boto3
import json
import os
import time
from datetime import datetime

OPPORTUNITY_TYPE = "idle_ebs_volume"
WORKGROUP = os.environ.get("REDSHIFT_WORKGROUP", "finops-redshift-serverless-workgroup")
DATABASE  = os.environ.get("REDSHIFT_DATABASE", "dev")
REGION    = os.environ.get("AWS_REGION", "ap-southeast-2")

# Thresholds derived from opportunity description
THRESHOLD_MAX_READ_OPS    = 0      # zero read IOPS over lookback window
THRESHOLD_MAX_WRITE_OPS   = 0      # zero write IOPS over lookback window
THRESHOLD_LOOKBACK_DAYS   = 30     # minimum lookback period to trust the data
THRESHOLD_DETACHED_BONUS  = 0.2    # extra confidence if volume is in "available" (unattached) state

# EBS pricing estimates (USD/GB/month) by volume type — approximate ap-southeast-2 prices
EBS_PRICE_PER_GB = {
    "gp2":  0.114,
    "gp3":  0.096,
    "io1":  0.138,
    "io2":  0.138,
    "st1":  0.051,
    "sc1":  0.029,
    "standard": 0.080,
}
DEFAULT_PRICE_PER_GB = 0.114  # fallback to gp2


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


def load_unreasoned(workgroup=WORKGROUP, database=DATABASE, region=REGION):
    opp_type = OPPORTUNITY_TYPE.replace("'", "''")
    result   = run_sql(
        f"SELECT finding_id, resource_id, enriched_data, collected_at "
        f"FROM public.custom_opportunity_findings "
        f"WHERE opportunity_type = '{opp_type}' AND verdict IS NULL",
        workgroup=workgroup, database=database, region=region
    )
    findings = []
    if result:
        for row in result.get("Records", []):
            findings.append({
                "finding_id":    row[0].get("stringValue"),
                "resource_id":   row[1].get("stringValue"),
                "enriched_data": row[2].get("stringValue"),
                "collected_at":  row[3].get("stringValue"),
            })
    return findings


def apply_reasoning(finding):
    data = json.loads(finding["enriched_data"])

    read_ops       = float(data.get("read_ops_sum", 0.0))
    write_ops      = float(data.get("write_ops_sum", 0.0))
    lookback_days  = int(data.get("lookback_days", 0))
    state          = data.get("state", "")
    volume_type    = data.get("volume_type", "gp2")
    size_gb        = float(data.get("size_gb", 0))
    attachments    = int(data.get("attachments", 0))

    # Verdict logic
    if lookback_days < THRESHOLD_LOOKBACK_DAYS:
        verdict    = "NEEDS_DATA"
        confidence = 0.3
        urgency_multiplier = 0.5
    elif read_ops <= THRESHOLD_MAX_READ_OPS and write_ops <= THRESHOLD_MAX_WRITE_OPS:
        verdict    = "REMEDIATE"
        # Base confidence: zero I/O is strong signal
        confidence = 0.85
        # Boost confidence if the volume is detached (available state)
        if state == "available":
            confidence = min(1.0, confidence + THRESHOLD_DETACHED_BONUS)
        # Reduce confidence slightly if still attached (in-use) — might be a standby
        if state == "in-use" and attachments > 0:
            confidence = max(0.5, confidence - 0.15)
        urgency_multiplier = 1.0
    else:
        verdict    = "SKIP"
        confidence = 0.9
        urgency_multiplier = 0.0

    # Estimated monthly savings
    price_per_gb      = EBS_PRICE_PER_GB.get(volume_type, DEFAULT_PRICE_PER_GB)
    estimated_savings = round(size_gb * price_per_gb, 4)  # monthly USD

    opportunity_score = round(estimated_savings * confidence * urgency_multiplier, 4)

    reasoning_output = json.dumps({
        "thresholds": {
            "max_read_ops":          THRESHOLD_MAX_READ_OPS,
            "max_write_ops":         THRESHOLD_MAX_WRITE_OPS,
            "required_lookback_days": THRESHOLD_LOOKBACK_DAYS,
        },
        "evidence": {
            "read_ops_sum":    read_ops,
            "write_ops_sum":   write_ops,
            "lookback_days":   lookback_days,
            "state":           state,
            "attachments":     attachments,
            "volume_type":     volume_type,
            "size_gb":         size_gb,
        },
        "confidence":          confidence,
        "urgency_multiplier":  urgency_multiplier,
        "price_per_gb_month":  price_per_gb,
    })

    return verdict, reasoning_output, opportunity_score, estimated_savings


def update_verdict(finding_id, verdict, reasoning_output, score, savings, workgroup=WORKGROUP, database=DATABASE, region=REGION):
    fid       = finding_id.replace("'", "''")
    v         = verdict.replace("'", "''")
    ro        = reasoning_output.replace("'", "''")
    run_sql(
        f"UPDATE public.custom_opportunity_findings "
        f"SET verdict = '{v}', "
        f"    reasoning_output = '{ro}', "
        f"    opportunity_score = {float(score)}, "
        f"    estimated_savings = {float(savings)}, "
        f"    updated_at = GETDATE() "
        f"WHERE finding_id = '{fid}'",
        workgroup=workgroup, database=database, region=region
    )


if __name__ == "__main__":
    findings = load_unreasoned(WORKGROUP, DATABASE, REGION)
    for f in findings:
        verdict, reasoning_output, score, savings = apply_reasoning(f)
        update_verdict(f["finding_id"], verdict, reasoning_output, score, savings, WORKGROUP, DATABASE, REGION)
    print(json.dumps({"reasoned": len(findings)}))
