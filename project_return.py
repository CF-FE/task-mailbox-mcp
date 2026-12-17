"""Opt-in, bounded projection for a project receipt. No execution or credentials."""
from hashlib import sha256
import json
from uuid import NAMESPACE_URL, UUID, uuid5


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def project_return(job, fetch):
    payload = job["payload"]
    if payload.get("project_receipt") != "lead-v1":
        return None
    target = payload.get("target")
    if (not isinstance(target, dict) or set(target) != {
            "instance_id", "workspace_id", "project_id", "issue_id", "thread_id", "comment_id", "lead_id"}
            or not isinstance(target["instance_id"], str) or not target["instance_id"]
            or payload.get("recipient") != "cloud-dot"
            or payload.get("report_route") != "task-mailbox:original-job"
            or payload.get("origin_task_id") != target["comment_id"]
            or job["cancel_requested"] is not False or job["status"] != "REPORTED_COMPLETED"
            or job["payload_hash"] != digest(payload)):
        return None
    try:
        if any(str(UUID(str(v))) != v for k, v in target.items() if k != "instance_id"):
            return None
    except ValueError:
        return None
    parent = target["comment_id"]
    key, version = job["job_id"], job["latest_result_version"]
    if key != "review-" + parent or type(version) is not int or version < 1:
        return None
    row = fetch(key, version)
    result = row["result"]
    if (row["job_id"] != key or row["version"] != version or row["status"] != job["status"]
            or not isinstance(result, dict) or row["result_hash"] != digest(result)
            or result.get("source_comment_id") != parent or result.get("reporter") != "cloud-dot"):
        return None
    finding = {"verified": "已核实", "gap": "缺证", "conflict": "存在冲突"}.get(str(result.get("finding")))
    if not finding:
        return None
    marker = f"mailbox-review/1 {key} v{version}"
    return {k: target[k] for k in ("instance_id", "workspace_id", "project_id", "issue_id", "thread_id")} | {
        "parent_id": parent, "target_type": "agent", "target_id": target["lead_id"],
        "request_id": str(uuid5(NAMESPACE_URL, marker)),
        "content": f"{marker}\nG8 核查结论为{finding}。结果摘要 {row['result_hash']}。"
                   "请按原请求具名回复核收范围、缺项与下一步。核收不授予执行权。"}
