"""
Generate queue (SQS standard queue fus-content-generate + DLQ,
infra/content_generate.tf). One message per generation attempt:

    {"ownerSub": ..., "ideaId": ..., "attempt": <int>}

The worker (content/generate.py) ignores a message whose attempt is not the
idea's current generateAttempt or whose idea isn't `generating`, so
duplicate deliveries and superseded attempts are harmless.
"""
import json
import os

GENERATE_QUEUE_URL = os.environ.get("CONTENT_GENERATE_QUEUE_URL", "")

_sqs = None


def _client():
    global _sqs
    if _sqs is None:
        import boto3
        _sqs = boto3.client("sqs")
    return _sqs


class QueueNotConfigured(Exception):
    pass


def enqueueGenerate(ownerSub, ideaId, attempt):
    if not GENERATE_QUEUE_URL:
        raise QueueNotConfigured("CONTENT_GENERATE_QUEUE_URL is not set")
    _client().send_message(
        QueueUrl=GENERATE_QUEUE_URL,
        MessageBody=json.dumps({"ownerSub": ownerSub, "ideaId": ideaId, "attempt": int(attempt)}),
    )
