from copy import deepcopy
from unittest import TestCase
from uuid import uuid4

from project_return import digest, project_return


class ReceiptTest(TestCase):
    def setUp(self):
        target = {k: str(uuid4()) for k in ("workspace_id","project_id","issue_id","thread_id","comment_id","lead_id")}
        target["instance_id"] = "fixture"
        parent = target["comment_id"]
        payload = dict(target=target, project_receipt="lead-v1", recipient="cloud-dot",
                       report_route="task-mailbox:original-job", origin_task_id=parent)
        self.job = dict(payload=payload, payload_hash=digest(payload), job_id="review-"+parent,
                        cancel_requested=False, latest_result_version=1, status="REPORTED_COMPLETED")
        data = dict(reporter="cloud-dot", finding="verified", source_comment_id=parent, summary="private")
        self.row = dict(job_id=self.job["job_id"], status=self.job["status"], result=data,
                        result_hash=digest(data), version=1)

    def test_single_version_and_minimal_projection(self):
        fetch = lambda *args: self.row
        first = project_return(self.job, fetch)
        self.assertEqual(first, project_return(self.job, fetch))
        self.assertNotIn("private", str(first))
        for change in (dict(job_id="t5-standard-sample"), dict(cancel_requested=True),
                       dict(status="UNKNOWN"), dict(latest_result_version=2), dict(payload_hash="")):
            self.assertIsNone(project_return(self.job | change, fetch))
        for change in (dict(recipient="other"), dict(project_receipt=None),
                       dict(origin_task_id="other"), dict(report_route="elsewhere")):
            job = deepcopy(self.job)
            job["payload"].update(change)
            job["payload_hash"] = digest(job["payload"])
            self.assertIsNone(project_return(job, fetch))
        for change in (dict(reporter="other"), dict(finding="approved"), dict(source_comment_id="other")):
            data = self.row["result"] | change
            self.assertIsNone(project_return(self.job, lambda *a: self.row | dict(result=data, result_hash=digest(data))))
