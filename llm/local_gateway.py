"""Private Unix-socket model worker shared by all Curie application processes.

The directory and socket are owner-only. Requests have bounded frames and timeouts,
and inference is serialized inside the worker, which owns the only model cache.
No tools, credentials, conversation persistence, or external providers live here.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import struct
import threading

from llm.chat_prompt import ChatPrompt, as_chat_prompt

MAX_FRAME = 2 * 1024 * 1024


def _read_exact(connection, size):
    chunks = bytearray()
    while len(chunks) < size:
        chunk = connection.recv(size - len(chunks))
        if not chunk:
            raise ConnectionError("incomplete_gateway_frame")
        chunks.extend(chunk)
    return bytes(chunks)


def receive(connection):
    size = struct.unpack("!I", _read_exact(connection, 4))[0]
    if size > MAX_FRAME:
        raise ValueError("gateway_frame_too_large")
    return json.loads(_read_exact(connection, size))


def send(connection, value):
    payload = json.dumps(value, ensure_ascii=False).encode()
    if len(payload) > MAX_FRAME:
        raise ValueError("gateway_frame_too_large")
    connection.sendall(struct.pack("!I", len(payload)) + payload)


def _check_socket(path):
    info = Path(path).lstat()
    parent = Path(path).parent.stat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or parent.st_uid != os.getuid()
        or parent.st_mode & 0o077
    ):
        raise PermissionError("gateway_socket_not_private")


def request(prompt, **kwargs):
    """Fail closed if the gateway is unavailable; never load a duplicate model."""
    path = os.environ["CURIE_INFERENCE_SOCKET"]
    _check_socket(path)
    prompt = as_chat_prompt(prompt)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(
            float(os.getenv("CURIE_INFERENCE_TIMEOUT_SECONDS", "240"))
        )
        connection.connect(path)
        send(
            connection,
            {
                "messages": prompt.messages,
                "evidence": prompt.evidence,
                "json_output": prompt.json_output,
                "json_schema": prompt.json_schema,
                **(
                    {"tools": prompt.tools, "tool_choice": prompt.tool_choice}
                    if prompt.tools
                    else {}
                ),
                **kwargs,
            },
        )
        result = receive(connection)
    if not isinstance(result, dict) or not isinstance(result.get("text"), str):
        raise ValueError("invalid_gateway_response")
    return result["text"]


def status():
    """Owner-only operational metadata, never prompts or responses."""
    path = os.environ["CURIE_INFERENCE_SOCKET"]
    _check_socket(path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(path)
        send(connection, {"operation": "status"})
        return receive(connection)


def request_embed(text: str) -> list[float] | None:
    """Compute a dense embedding vector via the shared curie-inference CPU engine."""
    path = os.environ.get("CURIE_INFERENCE_SOCKET", "").strip()
    if not path:
        return None
    _check_socket(path)
    clean = " ".join(str(text or "").split())[:2000]
    if not clean:
        return None
    timeout = max(0.5, float(os.getenv("CURIE_EMBEDDING_TIMEOUT_SECONDS", "5.0")))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(path)
        send(connection, {"operation": "embed", "text": clean})
        result = receive(connection)
    if isinstance(result, dict) and isinstance(result.get("embedding"), list):
        return result["embedding"]
    return None


def request_stream(prompt, on_delta, **kwargs):
    """Internal draft transport, NOT a verified user-facing token stream.

    Deltas can contain reasoning or text removed by final cleanup. Consumers
    must buffer them until their own review policy allows release. No failover
    or replay is attempted after emission. A callback exception closes the
    socket, stopping the worker at its next write (not during native prefill).
    """
    path = os.environ["CURIE_INFERENCE_SOCKET"]
    _check_socket(path)
    prompt = as_chat_prompt(prompt)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(
            float(os.getenv("CURIE_INFERENCE_TIMEOUT_SECONDS", "240"))
        )
        connection.connect(path)
        send(
            connection,
            {
                **kwargs,
                "messages": prompt.messages,
                "evidence": prompt.evidence,
                "json_output": prompt.json_output,
                "json_schema": prompt.json_schema,
                "stream": True,
            },
        )
        total = 0
        while True:
            event = receive(connection)
            if not isinstance(event, dict):
                raise ValueError("invalid_gateway_stream")
            if (
                event.get("type") == "draft_delta"
                and isinstance(event.get("text"), str)
                and event["text"]
            ):
                total += len(event["text"].encode("utf-8"))
                if total > MAX_FRAME:
                    raise ValueError("gateway_stream_too_large")
                on_delta(event["text"])
            elif event.get("type") == "done" and isinstance(event.get("text"), str):
                return event["text"]
            elif event.get("type") == "error":
                raise RuntimeError("gateway_stream_failed")
            else:
                raise ValueError("invalid_gateway_stream")


def execute(payload, ask, on_delta=None):
    if not isinstance(payload, dict):
        raise ValueError("invalid_gateway_request")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
        raise ValueError("invalid_gateway_messages")
    for item in messages:
        if (
            not isinstance(item, dict)
            or item.get("role") not in {"system", "user", "assistant"}
            or not isinstance(item.get("content"), str)
        ):
            raise ValueError("invalid_gateway_message")
    name = payload.get("model_name")
    if name and (
        not isinstance(name, str)
        or Path(name).name != name
        or not name.endswith(".gguf")
    ):
        raise ValueError("invalid_gateway_model")
    role = payload.get("role")
    if role is not None and role not in {
        "general",
        "fast",
        "reasoning",
        "deep_reasoning",
        "coding",
        "agent",
        "critic",
        "vision",
        "npu",
        "alternate",
    }:
        raise ValueError("invalid_gateway_role")
    temperature = float(payload.get("temperature", 0.3))
    json_output = payload.get("json_output", False)
    if not isinstance(json_output, bool):
        raise ValueError("invalid_gateway_output_format")
    json_schema = payload.get("json_schema")
    if json_schema is not None and (
        not isinstance(json_schema, dict) or not json_output
    ):
        raise ValueError("invalid_gateway_json_schema")
    tools = payload.get("tools")
    tool_choice = payload.get("tool_choice")
    if tools is not None:
        if not isinstance(tools, list) or len(tools) > 16:
            raise ValueError("invalid_gateway_tools")
        for tool in tools:
            fn = tool.get("function") if isinstance(tool, dict) else None
            if (
                not isinstance(tool, dict)
                or tool.get("type") != "function"
                or not isinstance(fn, dict)
                or not isinstance(fn.get("name"), str)
                or not fn["name"].strip()
            ):
                raise ValueError("invalid_gateway_tools")
    if tool_choice is not None and not (
        tool_choice in {"auto", "none", "required"} or isinstance(tool_choice, dict)
    ):
        raise ValueError("invalid_gateway_tool_choice")
    tokens = payload.get("max_tokens")
    if not 0 <= temperature <= 2 or (
        tokens is not None and (not isinstance(tokens, int) or not 1 <= tokens <= 8192)
    ):
        raise ValueError("invalid_gateway_budget")
    text = "\n".join(m["role"] + ": " + m["content"] for m in messages)
    prompt = ChatPrompt(
        text,
        messages,
        evidence=payload.get("evidence", []),
        json_output=json_output,
        json_schema=json_schema,
        tools=tools,
        tool_choice=tool_choice,
    )
    streaming = payload.get("stream", False)
    if not isinstance(streaming, bool) or (
        streaming
        and (
            on_delta is None
            or json_output
            or tools
            or role not in {None, "general", "fast"}
        )
    ):
        raise ValueError("invalid_gateway_stream_request")
    options = {"on_delta": on_delta} if streaming else {}
    return ask(
        prompt,
        model_name=name,
        role=role,
        temperature=temperature,
        max_tokens=tokens,
        owner_scope=payload.get("owner_scope"),
        **options,
    )


class Gateway(socketserver.ThreadingUnixStreamServer):
    # Serialize model selection, eviction and generation together. Status and
    # embedding requests remain independent of long-running chat turns.
    generation_lock = threading.Lock()
    request_queue_size = 32
    daemon_threads = True
    allow_reuse_address = True


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(240)
        streaming = False
        try:
            payload = receive(self.request)
            streaming = isinstance(payload, dict) and payload.get("stream") is True
            from llm.manager import (
                MAX_MODELS_IN_CACHE,
                active_embedding_model_name,
                ask_llm,
                embed_text_local,
                llama_models_cache,
                memory_status,
            )

            if isinstance(payload, dict) and payload.get("operation") == "status":
                send(
                    self.request,
                    {
                        "pid": os.getpid(),
                        "loaded_models": list(llama_models_cache),
                        "capacity": MAX_MODELS_IN_CACHE,
                        "gpu_capacity": 1,
                        "gpu_models": [
                            name
                            for name, model in llama_models_cache.items()
                            if getattr(model, "_curie_gpu_layers", 0) != 0
                        ],
                        "serialized": True,
                        **memory_status(),
                    },
                )
                return

            if isinstance(payload, dict) and payload.get("operation") == "embed":
                raw_text = payload.get("text")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    raise ValueError("invalid_gateway_embed_text")
                vec = embed_text_local(raw_text[:4000])
                send(
                    self.request,
                    {
                        "embedding": vec,
                        "model": active_embedding_model_name(),
                    },
                )
                return

            with self.server.generation_lock:
                result = execute(
                    payload,
                    ask_llm,
                    lambda text: send(
                        self.request, {"type": "draft_delta", "text": text}
                    ),
                )
            if streaming:
                if not isinstance(result, str) or result.startswith("[Error"):
                    send(self.request, {"type": "error"})
                else:
                    send(self.request, {"type": "done", "text": result})
            else:
                send(self.request, {"text": result})
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            try:
                send(
                    self.request,
                    (
                        {"type": "error"}
                        if streaming
                        else {"text": "[Error: local model request failed]"}
                    ),
                )
            except OSError:
                pass


def _apply_worker_niceness() -> None:
    """Lower worker CPU priority slightly so OS, SSH, and UI stay responsive."""
    raw = os.getenv("CURIE_INFERENCE_NICE", "5").strip()
    if not raw:
        return
    try:
        delta = max(0, min(19, int(raw)))
        if delta > 0 and hasattr(os, "nice"):
            os.nice(delta)
    except (OSError, ValueError):
        pass


def _start_idle_reaper(stop_event: threading.Event) -> threading.Thread | None:
    """Periodically unload idle GGUF/NPU models to return unified RAM to the host."""
    try:
        idle_seconds = float(os.getenv("LLM_IDLE_UNLOAD_SECONDS", "0"))
    except (TypeError, ValueError):
        idle_seconds = 0.0
    if idle_seconds <= 0:
        return None
    interval = min(30.0, max(5.0, idle_seconds / 4.0))

    def _reaper() -> None:
        from llm.accelerators import unload_idle_npu
        from llm.manager import unload_idle_models

        while not stop_event.wait(interval):
            try:
                unload_idle_models(idle_seconds)
                unload_idle_npu(idle_seconds)
            except Exception:
                pass

    thread = threading.Thread(target=_reaper, daemon=True, name="llm-idle-reaper")
    thread.start()
    return thread


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    args = parser.parse_args()
    path = Path(args.socket).absolute()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise PermissionError("gateway_directory_not_private")
    # Hold an exclusive lifetime lock. Never unlink another live worker's socket.
    import fcntl

    lock_fd = os.open(
        str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if path.exists():
        _check_socket(path)
        path.unlink()
    os.environ["CURIE_INFERENCE_WORKER"] = "1"
    os.environ["CURIE_INFERENCE_SOCKET"] = str(path)
    os.umask(0o077)
    _apply_worker_niceness()
    stop_reaper = threading.Event()
    reaper = _start_idle_reaper(stop_reaper)
    with Gateway(str(path), Handler) as server:
        print("Curie private inference gateway ready", flush=True)
        try:
            server.serve_forever(poll_interval=0.2)
        finally:
            stop_reaper.set()
            if reaper is not None:
                reaper.join(timeout=2)
            path.unlink(missing_ok=True)
            os.close(lock_fd)


if __name__ == "__main__":
    main()
