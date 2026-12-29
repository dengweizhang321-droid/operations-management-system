"""假的钉钉备货表：记住每一行，能按命令注入失败和“做成了但没回应”。不连任何外部服务。"""
from __future__ import annotations

import json

from inventory.dingtalk_sync import DingTalkReplenishmentGateway, DwsCli, load_target
from inventory.errors import InventoryApiError


APPROVAL_CONFIG = {
    "workflowId": "workflow-1",
    "fields": {
        "recordNo": {"id": "fldNo", "name": "备货编号", "type": "autoNumber"},
        "approvalStatus": {"id": "fldState", "name": "备货审批状态", "type": "text"},
        "approvalUrl": {"id": "fldLink", "name": "查看审批单", "type": "url"},
        "attachments": {"id": "fldFiles", "name": "批量附图", "type": "attachment"},
    },
}
WRITE_COMMANDS = {"create", "update", "delete", "upload", "remove", "run"}


class FakeTable:
    def __init__(self) -> None:
        self.target = load_target()
        self.records: dict[str, dict[str, object]] = {}
        self.commands: list[list[str]] = []
        self.files: dict[str, tuple[str, int]] = {}  # fileToken -> (文件名, 大小)
        self.puts: list[str] = []
        self.runs: list[str] = []
        self.next_number = 3021
        self.flow_fills = True  # 流程运行后立刻回填审批状态和链接
        self.flow_rejects = False  # 运行结果里这一行明确失败
        self.failures: list[list[object]] = []  # [命令前缀, 方式, 剩余次数]

    # 注入：方式 "error" 是没做就报错，"lost" 是做成了但回应丢了。
    def fail(self, prefix: str, how: str = "error", times: int = 1) -> None:
        self.failures.append([tuple(prefix.split()), how, times])

    def gateway(self) -> DingTalkReplenishmentGateway:
        return DingTalkReplenishmentGateway(self.target, DwsCli(self.target, self))

    def writes(self) -> list[list[str]]:
        return [args for args in self.commands if args[2] in WRITE_COMMANDS]

    def cell(self, record_id: str, key: str):
        fields = {name: field["id"] for name, field in APPROVAL_CONFIG["fields"].items()}
        fields.update({name: field["id"] for name, field in self.target.fields.items()})
        return self.records[record_id].get(fields[key])

    def click(self, record_id: str) -> None:
        """有人点了“备货流程发起”，现有流程回填状态和链接。"""
        self.set_cell(record_id, "approvalStatus", "审批中")
        self.set_cell(record_id, "approvalUrl", {"text": "审批单", "link": f"https://example.invalid/{record_id}"})

    def set_cell(self, record_id: str, key: str, value) -> None:
        fields = {name: field["id"] for name, field in APPROVAL_CONFIG["fields"].items()}
        fields.update({name: field["id"] for name, field in self.target.fields.items()})
        self.records[record_id][fields[key]] = value

    def put(self, url: str, headers: dict, content: bytes) -> None:
        for failure in self.failures:
            if failure[0] == ("put",) and failure[2]:
                failure[2] -= 1
                raise InventoryApiError("附图上传失败", code="service_unavailable", status=503)
        self.puts.append(url.rsplit("/", 1)[-1])

    def __call__(self, args: list[str]) -> dict[str, object]:
        self.commands.append(args)
        for failure in self.failures:
            if failure[2] and tuple(args[:len(failure[0])]) == failure[0]:
                failure[2] -= 1
                if failure[1] == "lost":
                    self._handle(args)
                raise InventoryApiError("钉钉请求超时", code="service_unavailable", status=503)
        return self._handle(args)

    @staticmethod
    def _arg(args: list[str], name: str) -> str:
        return args[args.index(name) + 1]

    def _fields(self):
        return [*self.target.fields.values(), *APPROVAL_CONFIG["fields"].values()]

    def _read(self, record_id: str, wanted: set[str]) -> dict[str, object]:
        types = {field["id"]: field["type"] for field in self._fields()}
        cells = {}
        for field_id, value in self.records[record_id].items():
            if field_id not in wanted or value in (None, "", []):
                continue
            kind = types[field_id]
            if kind == "number":
                cells[field_id] = str(value)
            elif kind == "date":
                cells[field_id] = f"{str(value)[:10]}T00:00:00+08:00"
            elif kind == "singleSelect":
                cells[field_id] = {"id": f"opt-{value}", "name": value}
            elif kind == "department":
                cells[field_id] = [{"departmentId": row["deptId"], "name": "运营组"} for row in value]
            elif kind == "attachment":
                cells[field_id] = [
                    {"filename": self.files[item["fileToken"]][0], "size": self.files[item["fileToken"]][1],
                     "resourceId": item["fileToken"]} if "fileToken" in item else item
                    for item in value]
            else:
                cells[field_id] = value
        return {"recordId": record_id, "cells": cells}

    def _handle(self, args: list[str]) -> dict[str, object]:
        path = tuple(args[:3])
        if path == ("aitable", "table", "get"):
            return {"data": {"tables": [{
                "tableId": self.target.table_id, "tableName": self.target.table_name,
                "fields": [{"fieldId": field["id"], "fieldName": field["name"], "type": field["type"]}
                           for field in self._fields()],
            }]}}
        if path == ("aitable", "field", "get"):
            names = {
                self.target.fields["brand"]["id"]: ["志高", "特睿思"],
                self.target.fields["warehouse"]["id"]: ["广东仓", "京东自营实物仓"],
                self.target.fields["requiresInspection"]["id"]: ["是", "否"],
            }
            field_id = self._arg(args, "--field-ids")
            return {"data": {"fields": [{"fieldId": field_id, "config": {
                "options": [{"id": f"opt-{name}", "name": name} for name in names[field_id]]}}]}}
        if path == ("contact", "user", "search"):
            name = self._arg(args, "--query")
            return {"result": [{"name": name, "userId": f"user-{name}"}]}
        if path == ("contact", "user", "get"):
            uid = self._arg(args, "--ids")
            if uid.startswith("user-") and len(uid) > len("user-"):
                return {"data": [{"orgEmployeeModel": {"orgUserId": uid, "orgUserName": uid.removeprefix("user-")}}]}
            return {"data": []}
        if path == ("contact", "dept", "search"):
            name = self._arg(args, "--query")
            return {"deptList": [{"deptId": 9001, "deptName": f"公司-运营部-<red>{name}</red>"}]}
        if path == ("aitable", "record", "create"):
            created = []
            for row in json.loads(self._arg(args, "--records")):
                number = self.next_number
                self.next_number += 1
                record_id = f"rec{number}"
                self.records[record_id] = {**row["cells"], APPROVAL_CONFIG["fields"]["recordNo"]["id"]: f"备货{number}"}
                created.append(record_id)
            return {"success": True, "data": {"recordIds": created}}
        if path == ("aitable", "record", "update"):
            for row in json.loads(self._arg(args, "--records")):
                self.records[row["recordId"]].update(row["cells"])
            return {"success": True, "data": {}}
        if path == ("aitable", "record", "query"):
            wanted = set(self._arg(args, "--field-ids").split(","))
            if "--record-ids" in args:
                ids = [item for item in self._arg(args, "--record-ids").split(",") if item in self.records]
            else:
                condition = json.loads(self._arg(args, "--filters"))["operands"][0]["operands"]
                ids = [record_id for record_id, cells in self.records.items()
                       if condition[1] in str(cells.get(condition[0], ""))]
            return {"data": {"records": [self._read(record_id, wanted) for record_id in ids]}}
        if path == ("aitable", "attachment", "upload"):
            token = f"file{len(self.files) + 1}"
            self.files[token] = (self._arg(args, "--file-name"), int(self._arg(args, "--size")))
            return {"data": {"uploadUrl": f"https://upload.invalid/{token}", "fileToken": token,
                             "uploadHeaders": {"Content-Type": "image/png"}}}
        if path == ("aitable", "workflow", "run"):
            record_id = self._arg(args, "--record-ids")
            if self.flow_rejects:
                return {"success": True, "data": {"results": [
                    {"recordId": record_id, "success": False, "errorMsg": "必填项为空"}]}}
            self.runs.append(record_id)
            if self.flow_fills:
                self.click(record_id)
            return {"success": True, "data": {"results": [
                {"recordId": record_id, "success": True, "executionId": f"exec-{len(self.runs)}"}]}}
        raise AssertionError(f"unexpected DWS command: {args}")
