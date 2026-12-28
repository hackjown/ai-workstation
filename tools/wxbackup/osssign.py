"""v4.0.94: 阿里云 OSS V1 签名（Authorization: OSS AccessKeyId:Signature）的参考实现。

iPhone 端（apps/ios/Sources/WxBackupOSS.swift）拿 115 给的 STS 临时凭证直接把密文分片传到 OSS，签名算法与这里一致，
tests/data/wxbackup_vectors.json 里的签名用例由 CI 用 Swift 核对。

    StringToSign = VERB \\n Content-MD5 \\n Content-Type \\n Date \\n CanonicalizedOSSHeaders CanonicalizedResource
    CanonicalizedOSSHeaders = 所有 x-oss-* 头（小写、按名字排序）"name:value\\n"
    CanonicalizedResource   = /bucket/object[?子资源]  —— 只签 uploads / uploadId / partNumber 这类子资源，按名字排序
"""
from __future__ import annotations

import base64
import hashlib
import hmac

SUBRESOURCES = {"acl", "uploads", "location", "cors", "logging", "website", "referer", "lifecycle", "delete", "append",
                "tagging", "objectMeta", "uploadId", "partNumber", "security-token", "position", "img", "style",
                "styleName", "replication", "replicationProgress", "replicationLocation", "cname", "bucketInfo",
                "comp", "qos", "live", "status", "vod", "startTime", "endTime", "symlink", "x-oss-process",
                "response-content-type", "response-content-language", "response-expires", "response-cache-control",
                "response-content-disposition", "response-content-encoding", "udf", "udfName", "udfImage", "udfId",
                "udfImageDesc", "udfApplication", "udfApplicationLog", "restore", "callback", "callback-var",
                "policy", "stat", "encryption", "versions", "versioning", "versionId", "sequential"}


def canonical_resource(bucket: str, key: str, query: dict) -> str:
    res = f"/{bucket}/{key}"
    subs = sorted(k for k in query if k in SUBRESOURCES)
    if subs:
        res += "?" + "&".join(k if query[k] in (None, "") else f"{k}={query[k]}" for k in subs)
    return res


def string_to_sign(verb: str, content_md5: str, content_type: str, date: str, headers: dict, bucket: str, key: str,
                   query: dict) -> str:
    oss = sorted((k.lower().strip(), str(v).strip()) for k, v in headers.items() if k.lower().startswith("x-oss-"))
    can_h = "".join(f"{k}:{v}\n" for k, v in oss)
    return f"{verb}\n{content_md5}\n{content_type}\n{date}\n{can_h}{canonical_resource(bucket, key, query)}"


def sign(secret: str, sts: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), sts.encode("utf-8"), hashlib.sha1).digest()).decode()


def authorization(access_key_id: str, secret: str, verb: str, content_md5: str, content_type: str, date: str,
                  headers: dict, bucket: str, key: str, query: dict) -> str:
    return f"OSS {access_key_id}:" + sign(secret, string_to_sign(verb, content_md5, content_type, date, headers,
                                                                  bucket, key, query))
