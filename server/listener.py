from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import queue
import select
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field

from common.protocol import CommandType, Frame, FrameCodec, FrameType
from common.security import require_loopback, require_private_network
from server.audit import AuditLogger
from server.dispatcher import CommandDispatcher
from server.exam_manager import ExamManager
from server.repository import ExamRepository
from server.rbac import Role


logger = logging.getLogger(__name__)


# Active agent slot kept by the server.
# Each connected client has a socket, queue, and lifecycle state for request dispatching.
@dataclass
class AgentConnection:
    client_id: str
    connection: socket.socket
    requests: queue.Queue = field(default_factory=queue.Queue)
    connected_at: float = field(default_factory=time.time)
    active: bool = True


@dataclass
class AgentRequest:
    frame: Frame
    completed: threading.Event = field(default_factory=threading.Event)
    response: Frame | None = None
    error: str | None = None


# Accepts TCP connections, authenticates console/agent peers, and routes every RPC to the right handler.
class ServerListener:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8090,
        admin_token: str | None = None,
        agent_token: str | None = None,
        audit_logger: AuditLogger | None = None,
        dispatcher: CommandDispatcher | None = None,
        repository: ExamRepository | None = None,
    ):
        self.host = host.strip()
        self.port = port
        self.admin_token = admin_token or os.environ.get("RPMC_ADMIN_TOKEN", "")
        self.agent_token = agent_token or os.environ.get("RPMC_AGENT_TOKEN", "")
        self.audit = audit_logger or AuditLogger()
        self.dispatcher = dispatcher or CommandDispatcher()
        self._repository = repository
        self._server_socket: socket.socket | None = None
        self._stop_event = threading.Event()
        self._metrics_thread: threading.Thread | None = None
        self._metrics_interval_seconds = max(
            1.0,
            float(os.environ.get("RPMC_AGENT_METRICS_INTERVAL_SECONDS", "60")),
        )
        self._agents: dict[str, AgentConnection] = {}
        self._agents_lock = threading.RLock()
        self._screen_streams: dict[str, threading.Event] = {}
        self._screen_streams_lock = threading.Lock()

        allow_private_network = os.environ.get("RPMC_ALLOW_PRIVATE_NETWORK", "0") in {"1", "true", "TRUE", "yes"}
        try:
            if allow_private_network:
                require_private_network(host)
            else:
                require_loopback(host)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @property
    def repository(self) -> ExamRepository:
        if self._repository is None:
            self._repository = ExamManager.get_instance().repository
        return self._repository

    @property
    def bound_port(self) -> int:
        if self._server_socket is None:
            raise RuntimeError("Server has not started")
        return self._server_socket.getsockname()[1]

    def start(self) -> None:
        if len(self.admin_token) < 16 or len(self.agent_token) < 16:
            raise RuntimeError(
                "Set RPMC_ADMIN_TOKEN and RPMC_AGENT_TOKEN to separate secrets of at least 16 characters"
            )
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_socket.bind((self.host, self.port))
        self._server_socket.listen(32)
        self._server_socket.settimeout(0.5)
        self._metrics_thread = threading.Thread(
            target=self._collect_agent_metrics_loop,
            name="RPMC-agent-metrics",
            daemon=True,
        )
        self._metrics_thread.start()
        mode = "LAN/private network" if os.environ.get("RPMC_ALLOW_PRIVATE_NETWORK", "0") in {"1", "true", "TRUE", "yes"} else "loopback only"
        print(f"RPMC Server listening on {self.host}:{self.bound_port} ({mode})")
        try:
            while not self._stop_event.is_set():
                try:
                    conn, _ = self._server_socket.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        break
                    raise
                threading.Thread(target=self._handle_connection, args=(conn,), daemon=True).start()
        finally:
            self.stop()

    def _handle_connection(self, conn: socket.socket) -> None:
        # First frame decides whether this socket is an agent, a console session, or an exam-specific client.
        with conn:
            try:
                first = FrameCodec.read_frame(conn)
                if first.command_type in (
                    CommandType.EXAM_STUDENT_REGISTER,
                    CommandType.EXAM_VIOLATION_REPORT,
                    CommandType.EXAM_SUBMIT_REQUEST,
                    CommandType.EXAM_CONFIG_GET,
                ):
                    self._serve_exam_tcp_client(conn, first)
                    return

                auth = self._json(first.payload)
                if first.command_type == CommandType.AUTH_REQUEST:
                    self._serve_agent(conn, auth)
                elif first.command_type == CommandType.SESSION_HELLO:
                    self._serve_console(conn, auth)
                else:
                    raise PermissionError("Unsupported connection handshake")
            except (OSError, ConnectionError, ValueError, PermissionError, KeyError, RuntimeError) as exc:
                try:
                    conn.sendall(self._encode_error(type(exc).__name__, str(exc)))
                except OSError:
                    pass

    def _serve_agent(self, conn: socket.socket, auth: dict) -> None:
        client_id = str(auth.get("client_id", "")).strip()
        token = str(auth.get("token", ""))
        if len(client_id) < 1 or len(client_id) > 50:
            raise ValueError("client_id must contain between 1 and 50 characters")
        if not hmac.compare_digest(token.encode("utf-8"), self.agent_token.encode("utf-8")):
            raise PermissionError("Agent authentication failed")
        system_info = auth.get("system_info")
        if not isinstance(system_info, dict):
            system_info = {}
        try:
            peer_ip = str(conn.getpeername()[0])
            self.repository.upsert_agent(
                client_id=client_id,
                hostname=self._optional_text(system_info.get("hostname"), 100),
                ip_address=peer_ip,
                os_info=self._optional_text(system_info.get("os_name"), None),
                cpu_count=self._optional_int(system_info.get("cpu_count")),
                total_ram_bytes=self._optional_int(system_info.get("total_ram_bytes")),
            )
            if all(key in system_info for key in ("cpu_percent", "ram_percent", "disk_percent")):
                self.repository.save_agent_hardware_metric(
                    client_id=client_id,
                    cpu_percent=float(system_info["cpu_percent"]),
                    ram_percent=float(system_info["ram_percent"]),
                    disk_percent=float(system_info["disk_percent"]),
                )
        except Exception as exc:
            raise RuntimeError(f"Không thể lưu thông tin agent {client_id!r}: {exc}") from exc

        agent = AgentConnection(client_id, conn)
        with self._agents_lock:
            previous = self._agents.get(client_id)
            if previous:
                previous.active = False
                try:
                    previous.connection.shutdown(socket.SHUT_RDWR)
                    previous.connection.close()
                except OSError:
                    pass
            self._agents[client_id] = agent
        conn.sendall(FrameCodec.encode(Frame(FrameType.CONTROL, CommandType.AUTH_RESPONSE, b'{"status":"ok"}')))
        try:
            while not self._stop_event.is_set() and agent.active:
                try:
                    request = agent.requests.get(timeout=0.25)
                except queue.Empty:
                    readable, _, _ = select.select([conn], [], [], 0)
                    if readable and not conn.recv(1, socket.MSG_PEEK):
                        agent.active = False
                    elif readable:
                        agent.active = False
                    continue
                try:
                    conn.sendall(FrameCodec.encode(request.frame))
                    request.response = FrameCodec.read_frame(conn)
                except (OSError, ConnectionError, ValueError) as exc:
                    request.error = str(exc)
                    agent.active = False
                finally:
                    request.completed.set()
                if request.error:
                    break
        finally:
            agent.active = False
            mark_offline = False
            with self._agents_lock:
                if self._agents.get(client_id) is agent:
                    del self._agents[client_id]
                    mark_offline = True
            if mark_offline:
                try:
                    self.repository.mark_agent_offline(client_id)
                except Exception:
                    logger.exception("Could not mark agent %s offline", client_id)

    @staticmethod
    def _optional_text(value: Any, max_length: int | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return text[:max_length] if max_length is not None else text

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        if value is None:
            return None
        try:
            result = int(value)
        except (TypeError, ValueError):
            return None
        return result if result >= 0 else None

    def _collect_agent_metrics_loop(self) -> None:
        frame = Frame(FrameType.CONTROL, CommandType.SYSTEM_INFO_REQUEST, b"")
        while not self._stop_event.wait(self._metrics_interval_seconds):
            with self._agents_lock:
                agents = [agent for agent in self._agents.values() if agent.active]
            for agent in agents:
                if self._stop_event.is_set():
                    return
                try:
                    response = self._request_agent(agent, frame)
                    if response.command_type == CommandType.ERROR_RESPONSE:
                        error = self._json(response.payload)
                        raise RuntimeError(error.get("message", "Agent rejected system info request"))
                    if response.command_type != CommandType.GENERIC_RESPONSE:
                        raise ValueError("Agent returned an invalid system-info response")
                    info = self._json(response.payload)
                    self.repository.save_agent_hardware_metric(
                        client_id=agent.client_id,
                        cpu_percent=float(info["cpu_percent"]),
                        ram_percent=float(info["ram_percent"]),
                        disk_percent=float(info["disk_percent"]),
                    )
                except Exception:
                    logger.exception("Could not collect hardware metrics for agent %s", agent.client_id)

    def _serve_console(self, conn: socket.socket, auth: dict) -> None:
        token = str(auth.get("token", ""))
        if not hmac.compare_digest(token.encode("utf-8"), self.admin_token.encode("utf-8")):
            raise PermissionError("Console authentication failed")
        conn.sendall(FrameCodec.encode(Frame(FrameType.CONTROL, CommandType.AUTH_RESPONSE, b'{"status":"ok","role":"ADMIN"}')))
        actor = str(auth.get("actor", "console"))[:128]
        while not self._stop_event.is_set():
            try:
                frame = FrameCodec.read_frame(conn)
            except (ConnectionError, OSError):
                return
            if frame.command_type != CommandType.GENERIC_RESPONSE:
                conn.sendall(self._encode_error("INVALID_REQUEST", "Expected a console RPC request"))
                continue
            request = self._json(frame.payload)
            try:
                if request.get("op") == "screen.stream":
                    self._stream_screen(conn, request, actor)
                    continue
                result = self._dispatch_console(request, actor)
                response = Frame(FrameType.CONTROL, CommandType.GENERIC_RESPONSE, json.dumps(result).encode("utf-8"))
                conn.sendall(FrameCodec.encode(response))
            except Exception as exc:
                try:
                    self.audit.log(actor, str(request.get("op", "unknown")), "failed", {"error": type(exc).__name__})
                except Exception:
                    logger.exception("Could not record failed console operation in audit log")
                conn.sendall(self._encode_error(type(exc).__name__, str(exc)))

    def _dispatch_console(self, request: dict, actor: str) -> dict:
        operation = str(request.get("op", ""))
        if operation == "client.list":
            with self._agents_lock:
                clients = [
                    {
                        "client_id": agent.client_id,
                        "connected": agent.active,
                        "connected_seconds": round(time.time() - agent.connected_at, 1),
                    }
                    for agent in self._agents.values()
                    if agent.active
                ]
            self.audit.log(actor, operation, "ok", {"count": len(clients)})
            return {"clients": clients}
        if operation == "audit.list":
            entries = self.audit.list_entries()
            self.audit.log(actor, operation, "ok", {"count": len(entries)})
            return {"entries": entries}
        if operation == "audit.verify":
            valid, message = self.audit.verify()
            self.audit.log(actor, operation, "ok" if valid else "failed", {"message": message})
            return {"valid": valid, "message": message}

        if operation.startswith("exam."):
            return self._dispatch_exam(request, actor)

        command, permission = self.dispatcher.resolve(Role.ADMIN, operation)
        client_id = str(request.get("client_id", "")).strip()
        if not client_id:
            raise ValueError("Select a connected agent")
        with self._agents_lock:
            agent = self._agents.get(client_id)
        if agent is None or not agent.active:
            raise ConnectionError(f"Agent {client_id!r} is not connected")
        if operation == "screen.stop":
            with self._screen_streams_lock:
                stream_event = self._screen_streams.get(client_id)
                if stream_event:
                    stream_event.set()

        payload_fields = {}
        if operation == "file.list":
            payload_fields["path"] = str(request.get("path", "."))
        elif operation == "file.download":
            payload_fields["path"] = str(request["path"])
        elif operation == "process.terminate":
            payload_fields["pid"] = int(request["pid"])
        elif operation == "screen.capture":
            payload_fields["force_full"] = bool(request.get("force_full", False))

        response = self._request_agent(
            agent,
            Frame(
                FrameType.CONTROL,
                command,
                json.dumps(payload_fields).encode("utf-8"),
            ),
        )
        if response.command_type == CommandType.ERROR_RESPONSE:
            error = self._json(response.payload)
            raise RuntimeError(error.get("message", "Agent rejected the request"))
        result = self._json(response.payload)
        self.audit.log(
            actor,
            operation,
            "ok",
            {"client_id": client_id, "permission": permission},
        )
        return result

    def _stream_screen(self, conn: socket.socket, request: dict, actor: str) -> None:
        client_id = str(request.get("client_id", "")).strip()
        self.dispatcher.resolve(Role.ADMIN, "screen.capture")
        if not client_id:
            raise ValueError("Select a connected agent")
        with self._agents_lock:
            agent = self._agents.get(client_id)
        if agent is None or not agent.active:
            raise ConnectionError(f"Agent {client_id!r} is not connected")

        stop_event = threading.Event()
        with self._screen_streams_lock:
            current = self._screen_streams.get(client_id)
            if current is not None and not current.is_set():
                raise RuntimeError(f"A screen stream is already active for {client_id!r}")
            self._screen_streams[client_id] = stop_event

        frames_sent = 0
        force_full = True
        self.audit.log(actor, "screen.stream", "started", {"client_id": client_id})
        try:
            conn.sendall(
                FrameCodec.encode(
                    Frame(
                        FrameType.CONTROL,
                        CommandType.GENERIC_RESPONSE,
                        json.dumps({"status": "STREAMING"}).encode("utf-8"),
                    )
                )
            )
            while not stop_event.is_set() and not self._stop_event.is_set() and agent.active:
                response = self._request_agent(
                    agent,
                    Frame(
                        FrameType.CONTROL,
                        CommandType.SCREEN_START_REQUEST,
                        json.dumps({"force_full": force_full}).encode("utf-8"),
                    ),
                    timeout=10,
                )
                if response.command_type == CommandType.ERROR_RESPONSE:
                    error = self._json(response.payload)
                    raise RuntimeError(error.get("message", "Agent rejected screen capture"))
                if response.command_type != CommandType.SCREEN_TILE_DATA:
                    raise ValueError("Agent returned an invalid screen-stream frame")
                conn.sendall(FrameCodec.encode(response))
                frames_sent += 1
                force_full = False
                stop_event.wait(0.12)
        finally:
            with self._screen_streams_lock:
                if self._screen_streams.get(client_id) is stop_event:
                    self._screen_streams.pop(client_id, None)
            try:
                self._request_agent(
                    agent,
                    Frame(FrameType.CONTROL, CommandType.SCREEN_STOP_REQUEST, b"{}"),
                    timeout=3,
                )
            except (ConnectionError, OSError, TimeoutError, RuntimeError):
                pass
            self.audit.log(
                actor,
                "screen.stream",
                "stopped",
                {"client_id": client_id, "frames_sent": frames_sent},
            )

    @staticmethod
    def _request_agent(
        agent: AgentConnection,
        frame: Frame,
        timeout: float = 20,
    ) -> Frame:
        if not agent.active:
            raise ConnectionError(f"Agent {agent.client_id!r} is disconnected")
        pending = AgentRequest(frame)
        agent.requests.put(pending)
        if not pending.completed.wait(timeout=timeout):
            raise TimeoutError(f"Timed out waiting for agent {agent.client_id!r}")
        if pending.error:
            raise ConnectionError(f"Agent request failed: {pending.error}")
        if pending.response is None:
            raise RuntimeError("Agent returned no response")
        return pending.response

    def _dispatch_exam(self, request: dict, actor: str) -> dict:
        op = str(request.get("op", ""))
        exam_mgr = ExamManager.get_instance()
        if op == "exam.config.get":
            return {"config": exam_mgr.get_config().to_dict()}
        if op == "exam.config.set":
            cfg = exam_mgr.update_config(request.get("config", {}), actor=actor)
            return {"status": "ok", "config": cfg.to_dict()}
        if op == "exam.students.list":
            return {"students": exam_mgr.get_students()}
        if op == "exam.student.warn":
            student_id = str(request.get("student_id", ""))
            message = str(request.get("message", "Giám thị nhắc nhở tập trung làm bài!"))
            student = exam_mgr.send_warning(student_id, message, actor=actor)
            return {"status": "ok", "student": student.to_dict()}
        if op == "exam.student.penalty":
            student_id = str(request.get("student_id", ""))
            reason = str(request.get("reason", "Trừ điểm thủ công bởi giám thị"))
            student, rec = exam_mgr.record_violation(student_id, "MANUAL_PENALTY", reason, manual=True, actor=actor)
            return {"status": "ok", "student": student.to_dict(), "violation": rec.to_dict()}
        if op == "exam.student.lock":
            student_id = str(request.get("student_id", ""))
            reason = str(request.get("reason", "Giám thị đình chỉ quyền làm bài"))
            student = exam_mgr.lock_student(student_id, reason, actor=actor)
            return {"status": "ok", "student": student.to_dict()}
        if op == "exam.student.reset_session":
            student_id = str(request.get("student_id", ""))
            reason = str(request.get("reason", "Giám thị cấp lại phiên thi"))
            student = exam_mgr.reset_student_session(student_id, reason=reason, actor=actor)
            return {"status": "ok", "student": student.to_dict()}
        if op == "exam.report.export":
            return {"csv": exam_mgr.export_csv_report()}
        if op == "exam.audit.list":
            return {"entries": exam_mgr.get_audit_logs()}
        if op == "exam.banks.list":
            return {"banks": exam_mgr.list_question_banks()}
        if op == "exam.create":
            exam = exam_mgr.create_exam(
                bank_id=int(request["bank_id"]),
                title=str(request.get("title", "Kỳ thi")),
                duration_minutes=int(request.get("duration_minutes", 45)),
                question_count=int(request["question_count"]) if request.get("question_count") else None,
                shuffle=bool(request.get("shuffle", True)),
                actor=actor,
            )
            return {"status": "ok", "exam": exam}
        if op == "exam.active.get":
            return {"exam": exam_mgr.get_active_exam()}
        if op == "exam.active.set":
            exam = exam_mgr.set_active_exam(int(request["exam_id"]), actor=actor)
            return {"status": "ok", "exam": exam}
        if op == "exam.status.set":
            status_val = str(request.get("status", "IN_PROGRESS"))
            res = exam_mgr.set_exam_status(status_val, actor=actor)
            return {"status": "ok", "exam": res, "config": exam_mgr.get_config().to_dict()}
        raise ValueError(f"Unknown exam operation: {op}")

    def _serve_exam_tcp_client(self, conn: socket.socket, initial_frame: Frame) -> None:
        exam_mgr = ExamManager.get_instance()
        client_ip = conn.getpeername()[0]
        frame = initial_frame
        while not self._stop_event.is_set():
            try:
                payload = self._json(frame.payload)
                if frame.command_type == CommandType.EXAM_STUDENT_REGISTER:
                    student = exam_mgr.register_student(
                        payload.get("student_id", ""),
                        payload.get("name", ""),
                        client_ip,
                    )
                    resp = Frame(FrameType.CONTROL, CommandType.EXAM_STUDENT_UPDATE, json.dumps(student.to_dict()).encode("utf-8"))
                    conn.sendall(FrameCodec.encode(resp))
                elif frame.command_type == CommandType.EXAM_VIOLATION_REPORT:
                    student, violation = exam_mgr.record_violation(
                        payload.get("student_id", ""),
                        payload.get("event", "UNKNOWN"),
                        payload.get("detail", ""),
                        manual=False,
                        actor=f"TCP_{payload.get('student_id', client_ip)}",
                    )
                    resp = Frame(FrameType.CONTROL, CommandType.EXAM_STUDENT_UPDATE, json.dumps({
                        "student": student.to_dict(),
                        "violation": violation.to_dict(),
                    }).encode("utf-8"))
                    conn.sendall(FrameCodec.encode(resp))
                elif frame.command_type == CommandType.EXAM_CONFIG_GET:
                    cfg = exam_mgr.get_config()
                    resp = Frame(FrameType.CONTROL, CommandType.EXAM_CONFIG_GET, json.dumps(cfg.to_dict()).encode("utf-8"))
                    conn.sendall(FrameCodec.encode(resp))
                elif frame.command_type == CommandType.EXAM_SUBMIT_REQUEST:
                    student = exam_mgr.submit_exam(
                        payload.get("student_id", ""),
                        payload.get("answers", {}),
                    )
                    resp = Frame(FrameType.CONTROL, CommandType.EXAM_STUDENT_UPDATE, json.dumps(student.to_dict()).encode("utf-8"))
                    conn.sendall(FrameCodec.encode(resp))
                else:
                    conn.sendall(self._encode_error("INVALID_COMMAND", "Unsupported exam TCP command"))

                frame = FrameCodec.read_frame(conn)
            except (ConnectionError, OSError, ValueError):
                break

    @staticmethod
    def _json(payload: bytes) -> dict:
        value = json.loads(payload.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value

    @staticmethod
    def _encode_error(name: str, message: str) -> bytes:
        payload = json.dumps({"error": name, "message": message}).encode("utf-8")
        return FrameCodec.encode(Frame(FrameType.CONTROL, CommandType.ERROR_RESPONSE, payload))

    def stop(self) -> None:
        self._stop_event.set()
        with self._screen_streams_lock:
            for stream_event in self._screen_streams.values():
                stream_event.set()
        if self._server_socket is not None:
            try:
                self._server_socket.close()
            except OSError:
                pass
        with self._agents_lock:
            agents = list(self._agents.values())
            self._agents.clear()
        for agent in agents:
            agent.active = False
            try:
                agent.connection.shutdown(socket.SHUT_RDWR)
                agent.connection.close()
            except OSError:
                pass
            try:
                self.repository.mark_agent_offline(agent.client_id)
            except Exception:
                logger.exception("Could not mark agent %s offline during shutdown", agent.client_id)
