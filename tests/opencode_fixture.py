"""An opencode 2.2.5 session store in a temporary folder, for the tests that read one.

The schema below is the text SQLite kept for the tables of a store that opencode itself
made: the tables the reader looks at, and the five that hold credentials, which are here
so that the tests can show nothing of them gets out. The rows are written with the shapes
measured in opencode's own rows.

The store stays open for writing until `close`, in WAL mode and never checkpointed, which
is how the reader finds one while opencode runs.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

READER_SCHEMA = """\
CREATE TABLE `event` (
          `id` text PRIMARY KEY,
          `aggregate_id` text NOT NULL,
          `seq` integer NOT NULL,
          `created` integer DEFAULT 0 NOT NULL,
          `type` text NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_event_aggregate_id_event_sequence_aggregate_id_fk` FOREIGN KEY (`aggregate_id`) REFERENCES `event_sequence`(`aggregate_id`) ON DELETE CASCADE
        );
CREATE TABLE `session_message` (
          `id` text PRIMARY KEY,
          `session_id` text NOT NULL,
          `type` text NOT NULL,
          `seq` integer NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_session_message_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
CREATE TABLE `session_part` (
          `message_id` text NOT NULL,
          `session_id` text NOT NULL,
          `ordinal` integer NOT NULL,
          `type` text NOT NULL,
          `call_id` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `session_part_pk` PRIMARY KEY(`message_id`, `ordinal`),
          CONSTRAINT `fk_session_part_message_id_session_message_id_fk` FOREIGN KEY (`message_id`) REFERENCES `session_message`(`id`) ON DELETE CASCADE,
          CONSTRAINT `fk_session_part_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
CREATE TABLE `session_v2` (
          `id` text PRIMARY KEY,
          `project_id` text NOT NULL,
          `workspace_id` text,
          `parent_id` text,
          `fork_session_id` text,
          `fork_boundary` text,
          `slug` text NOT NULL,
          `directory` text NOT NULL,
          `path` text,
          `title` text,
          `version` text NOT NULL,
          `share_url` text,
          `summary_additions` integer,
          `summary_deletions` integer,
          `summary_files` integer,
          `summary_diffs` text,
          `metadata` text,
          `cost` real DEFAULT 0 NOT NULL,
          `tokens_input` integer DEFAULT 0 NOT NULL,
          `tokens_output` integer DEFAULT 0 NOT NULL,
          `tokens_reasoning` integer DEFAULT 0 NOT NULL,
          `tokens_cache_read` integer DEFAULT 0 NOT NULL,
          `tokens_cache_write` integer DEFAULT 0 NOT NULL,
          `revert` text,
          `permission` text,
          `agent` text,
          `model` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `time_busy` integer,
          `time_idle` integer,
          `time_viewed` integer,
          `idle_outcome` text,
          `time_compacting` integer,
          `time_archived` integer,
          `time_suspended` integer,
          `resume_attempts` integer DEFAULT 0 NOT NULL,
          CONSTRAINT `fk_session_v2_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
        );
CREATE TABLE "migration" (id TEXT PRIMARY KEY, time_completed INTEGER NOT NULL);
CREATE UNIQUE INDEX `event_aggregate_seq_idx` ON `event` (`aggregate_id`,`seq`);
CREATE INDEX `event_aggregate_type_seq_idx` ON `event` (`aggregate_id`,`type`,`seq`);
CREATE UNIQUE INDEX `session_message_session_seq_idx` ON `session_message` (`session_id`,`seq`);
CREATE INDEX `session_message_session_type_seq_idx` ON `session_message` (`session_id`,`type`,`seq`);
CREATE INDEX `session_message_session_time_created_id_idx` ON `session_message` (`session_id`,`time_created`,`id`);
CREATE INDEX `session_message_time_created_idx` ON `session_message` (`time_created`);
CREATE INDEX `session_part_session_message_idx` ON `session_part` (`session_id`,`message_id`,`ordinal`);
CREATE INDEX `session_v2_project_idx` ON `session_v2` (`project_id`);
CREATE INDEX `session_v2_workspace_idx` ON `session_v2` (`workspace_id`);
CREATE INDEX `session_v2_parent_idx` ON `session_v2` (`parent_id`);
CREATE INDEX `session_v2_time_suspended_idx` ON `session_v2` (`time_suspended`) WHERE "session_v2"."time_suspended" is not null;
"""

CREDENTIAL_SCHEMA = """\
CREATE TABLE `account_state` (
          `id` integer PRIMARY KEY,
          `active_account_id` text,
          `active_org_id` text,
          CONSTRAINT `fk_account_state_active_account_id_account_id_fk` FOREIGN KEY (`active_account_id`) REFERENCES `account`(`id`) ON DELETE SET NULL
        );
CREATE TABLE `account` (
          `id` text PRIMARY KEY,
          `email` text NOT NULL,
          `url` text NOT NULL,
          `access_token` text NOT NULL,
          `refresh_token` text NOT NULL,
          `token_expiry` integer,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        );
CREATE TABLE `control_account` (
          `email` text NOT NULL,
          `url` text NOT NULL,
          `access_token` text NOT NULL,
          `refresh_token` text NOT NULL,
          `token_expiry` integer,
          `active` integer NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          CONSTRAINT `control_account_pk` PRIMARY KEY(`email`, `url`)
        );
CREATE TABLE `credential` (
          `id` text PRIMARY KEY,
          `integration_id` text,
          `label` text NOT NULL,
          `value` text NOT NULL,
          `connector_id` text,
          `method_id` text,
          `active` integer,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        );
CREATE TABLE `kv` (
          `key` text PRIMARY KEY,
          `value` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        );
"""

MIGRATIONS = """\
20260127222353_familiar_lady_ursula
20260211171708_add_project_commands
20260213144116_wakeful_the_professor
20260225215848_workspace
20260227213759_add_session_workspace_id
20260228203230_blue_harpoon
20260303231226_add_workspace_fields
20260309230000_move_org_to_state
20260312043431_session_message_cursor
20260323234822_events
20260410174513_workspace-name
20260413175956_chief_energizer
20260423070820_add_icon_url_override
20260427172553_slow_nightmare
20260428004200_add_session_path
20260501142318_next_venus
20260504145000_add_sync_owner
20260507164347_add_workspace_time
20260510033149_session_usage
20260511000411_data_migration_state
20260511173437_session-metadata
20260601010001_normalize_storage_paths
20260601202201_amazing_prowler
20260602002951_lowly_union_jack
20260602182828_add_project_directories
20260603001617_session_message_projection_indexes
20260603040000_session_message_projection_order
20260603141458_session_input_inbox
20260603160727_jittery_ezekiel_stane
20260604172448_event_sourced_session_input
20260605003541_add_session_context_snapshot
20260605042240_add_context_epoch_agent
20260611035744_credential
20260611192811_lush_chimera
20260612174303_project_dir_strategy
20260622142730_simplify_session_context_epoch
20260622170816_reset_v2_session_state
20260622202450_simplify_session_input
20260804233008_loose_psylocke
20260805200742_import_legacy_credentials
20260808023530_workspace_domain
20260811161259_execution_claim_attempts
20260812181746_session_inbox
20260812213948_worktree
20260819222447_session_viewed_state
20260823191254_nullable_workspace_binding
20260910120000_clear_v1_session_permission
20260923013825_project_time_active
20261007190000_azure_cli_external_credential
20261010180456_project_time_archived
20261024002554_session_allowance
20261024175301_drop_session_allowance
20261025123711_blob
20261025154125_drop_session_pending
20261026223005_schedule
20261029002625_session_part
20261029073502_session_time_busy
20261029165540_schedule_checks
20261030054400_job
""".split()

# 2026-12-19T12:00:00Z, in opencode's milliseconds.
T0 = 1797681600000

PLANTED = "planted-credential"
CREDENTIAL_TABLES = ("credential", "account", "account_state", "control_account", "kv")

MODEL = {"id": "model-a", "providerID": "provider-a", "variant": "default"}


def usage(
    input: int = 0, output: int = 0, reasoning: int = 0, read: int = 0, write: int = 0
) -> dict[str, Any]:
    """`data.tokens` as opencode writes it."""
    return {
        "input": input,
        "output": output,
        "reasoning": reasoning,
        "cache": {"read": read, "write": write},
    }


def tool(
    name: Any,
    status: str = "completed",
    created: Any = T0,
    completed: Any = T0 + 250,
    exit: Any = None,
    **state: Any,
) -> dict[str, Any]:
    """One tool item of an assistant row's `content`."""
    body: dict[str, Any] = {"status": status, "input": {}, "metadata": {}, **state}
    if status == "error":
        body["error"] = {"type": "tool.execution", "message": "File not found"}
    if exit is not None:
        body["metadata"] = {"status": "completed", "truncated": False, "exit": exit}
    time = {"created": created, "ran": created, "completed": completed}
    return {
        "type": "tool",
        "id": f"call_{name}",
        "name": name,
        "executed": False,
        "state": body,
        "time": {k: v for k, v in time.items() if v is not None},
    }


def inner(name: str, status: str = "completed", **input: Any) -> dict[str, Any]:
    """One call that the code of an `execute` call made, as opencode lists it: without an id,
    a time or a result, and without `input` when there were no arguments."""
    return {"tool": name, "status": status, **({"input": input} if input else {})}


def execute(*calls: Any, status: str = "completed", failed: bool = False, **item: Any) -> Any:
    """An `execute` call that ended, with the list of the calls its code made. Code that threw
    is `completed` too, and says so in its metadata."""
    metadata = {"toolCalls": list(calls), **({"error": True} if failed else {}), "truncated": False}
    return tool("execute", status, metadata=metadata, **item)


class OpencodeStore:
    """Writes a store row by row. Every row is committed as it is written."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA wal_autocheckpoint = 0")
        self.db.execute("PRAGMA synchronous = OFF")
        self.db.executescript("BEGIN;" + READER_SCHEMA + CREDENTIAL_SCHEMA)
        for migration in MIGRATIONS:
            self.insert("migration", id=migration, time_completed=T0)
        self.db.execute("COMMIT")
        self._ids = 0

    def close(self) -> None:
        self.db.close()

    def insert(self, table: str, **values: Any) -> None:
        columns = ", ".join(f'"{c}"' for c in values)
        marks = ", ".join("?" for _ in values)
        self.db.execute(
            f'INSERT INTO "{table}" ({columns}) VALUES ({marks})', tuple(values.values())
        )

    def session(self, id: str, **values: Any) -> str:
        self.insert(
            "session_v2",
            **{
                "id": id,
                "project_id": "project-a",
                "slug": "opencodes-own-slug",
                "directory": "C:/work/alpha",
                "version": "2.2.5",
                "time_created": T0,
                "time_updated": T0 + 1000,
                "time_idle": T0 + 1000,
                "idle_outcome": "succeeded",
                **values,
            },
        )
        return id

    def message(
        self, session: str, type: str, seq: Any, data: Any, id: str | None = None, at: Any = T0
    ) -> str:
        """A row of `session_message`. `data` is written as JSON unless it is a string."""
        self._ids += 1
        id = id or f"msg_{self._ids:026d}"
        self.insert(
            "session_message",
            id=id,
            session_id=session,
            type=type,
            seq=seq,
            time_created=at,
            time_updated=at,
            data=data if isinstance(data, str | bytes) else json.dumps(data),
        )
        return id

    def assistant(
        self,
        session: str,
        seq: Any,
        *content: Any,
        tokens: Any = None,
        id: str | None = None,
        at: Any = T0,
        **data: Any,
    ) -> str:
        body: dict[str, Any] = {
            "time": {"created": at, "streamed": at, "completed": at},
            "agent": "build",
            "model": MODEL,
            "content": list(content),
            "finish": "stop",
            **data,
        }
        if tokens is not None:
            body["tokens"] = tokens
        return self.message(session, "assistant", seq, body, id=id, at=at)

    def idle(self, session: str, seq: int, id: str | None = None, at: Any = T0) -> str:
        data = {"time": {"created": at}, "outcome": "succeeded"}
        return self.message(session, "idle", seq, data, id=id, at=at)

    def plant_credentials(self) -> None:
        """A planted value in every column of every credential table that takes text."""
        for table in CREDENTIAL_TABLES:
            columns = self.db.execute(f"PRAGMA table_info({table})").fetchall()
            self.insert(
                table,
                **{
                    name: 1 if kind.lower() == "integer" else f"{PLANTED}-{table}-{name}"
                    for _, name, kind, *_ in columns
                },
            )
