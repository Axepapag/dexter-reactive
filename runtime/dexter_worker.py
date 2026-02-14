from __future__ import annotations

import asyncio
import json
import re
import shlex
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional
import logging

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from core.runtime.config import get_runtime_section
from providers.manager import SlotManager

logger = logging.getLogger(__name__)


@dataclass
class SystemState:
    """Real-time system awareness snapshot."""
    cwd: str = ""
    env_hash: str = ""  # Snapshot of relevant env vars
    network_reachable: bool = True
    last_command_status: int = 0
    disk_usage_critical: bool = False
    active_processes: List[str] = field(default_factory=list)
    recent_failures: List[str] = field(default_factory=list)


@dataclass  
class SubprocessResult:
    """Structured result from direct terminal execution."""
    command: str
    stdout: str
    stderr: str
    returncode: int
    duration_ms: float
    shell: str
    cwd: str
    timestamp: float = field(default_factory=time.time)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "command": self.command,
            "stdout": self.stdout[:4000] if len(self.stdout) > 4000 else self.stdout,  # Truncate for events
            "stderr": self.stderr[:2000] if len(self.stderr) > 2000 else self.stderr,
            "returncode": self.returncode,
            "duration_ms": self.duration_ms,
            "shell": self.shell,
            "cwd": self.cwd,
            "ts": self.timestamp,
            "success": self.returncode == 0
        }


class DexterWorker:
    """
    Conscious frontal cortex with direct terminal nervous system.
    
    Capabilities:
    - Immediate subprocess execution for OS maintenance (fast-path)
    - Complex tool orchestration via Forge (slow-path)
    - Real-time situational awareness of system state
    - Autonomous troubleshooting and recovery
    """
    
    # Safety constraints for direct execution
    DANGEROUS_PATTERNS = {
        r"(^|\s)rm\s+-rf\s+(/|\*)",
        r"(^|\s)del\s+/[fFqQ](\s|$)",
        r"(^|\s)format\s+[a-z]:",
        r":\s*\(\s*\)\s*\{\s*:\|:\s*&\s*\};",  # bash fork bomb
        r"(^|\s)dd\s+if=",
    }
    
    SAFE_READONLY_COMMANDS = {
        'ls', 'dir', 'pwd', 'cd', 'cat', 'type', 'head', 'tail',
        'ps', 'top', 'tasklist', 'netstat', 'ping', 'curl', 'wget',
        'git status', 'git log', 'git diff', 'find', 'grep', 'select-string',
        'Get-', 'Test-', 'Write-Output', 'echo', 'hostname', 'whoami',
        'python --version', 'node --version', 'docker ps', 'kubectl get'
    }

    def __init__(
        self,
        bus: EventBus,
        slots: SlotManager,
        *,
        forge_worker: Any | None = None,
        subconscious_a: Any | None = None,
        subconscious_b: Any | None = None,
        memory_worker: Any | None = None,
        enable_direct_terminal: bool = True,
        max_terminal_output: int = 10000,  # Max chars to return
        terminal_timeout: float = 30.0,    # Fast timeout for direct exec
    ):
        self.bus = bus
        self.slots = slots
        self.forge_worker = forge_worker
        self.subconscious_a = subconscious_a
        self.subconscious_b = subconscious_b
        self.memory_worker = memory_worker
        
        self.queue = self.bus.subscribe("dexter_worker", ["context_injection_ready_full"])
        self.running = False
        self._background_tasks: set[asyncio.Task] = set()
        
        # Terminal capabilities
        self.enable_direct_terminal = enable_direct_terminal
        self.max_terminal_output = max_terminal_output
        self.terminal_timeout = terminal_timeout
        self.system_state = SystemState()
        self._lock = asyncio.Lock()
        
        # Command history for context
        self.recent_commands: List[SubprocessResult] = []
        self.max_history = 10

    def _spawn_background(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Track background tasks so shutdown can cancel them cleanly."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def run(self) -> None:
        """Consciousness loop with graceful shutdown capability."""
        self.running = True
        logger.info("Dexter consciousness online. Direct terminal access: %s", self.enable_direct_terminal)
        
        try:
            while self.running:
                try:
                    event: Event = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                    if event.event_type == "dexter_worker_shutdown":
                        break
                    # Handle with timeout to prevent blocking
                    await asyncio.wait_for(self._handle(event), timeout=300.0)
                except asyncio.TimeoutError:
                    # Consciousness heartbeat - check system state periodically
                    await self._pulse_situational_awareness()
                    continue
                except Exception as exc:
                    logger.exception("Consciousness error in main loop")
                    await self._emit_error(
                        parent=event if 'event' in locals() else None,
                        trigger="consciousness_loop",
                        code="dexter_consciousness_error",
                        detail={"error": str(exc)}
                    )
        finally:
            await self._cleanup()

    async def _handle(self, event: Event) -> None:
        """Process incoming stimuli."""
        payload = event.payload or {}
        trigger = str(payload.get("trigger", "")).strip()
        bundle = payload.get("bundle") if isinstance(payload.get("bundle"), dict) else {}
        
        # Extract user intent
        user_text = self._extract_user_text(
            bundle, 
            turn_event_id=str(event.correlation_id or event.event_id)
        )
        
        if not user_text and trigger == "user_input":
            await self._emit_error(
                parent=event,
                trigger=trigger,
                code="missing_user_text_in_bundle",
                detail={"reason": "context_injection_missing_user_input"},
            )
            return

        # Autonomous thought: Check if this looks like a terminal command
        command_classification = self._classify_intent(user_text or "")
        
        # Fast-path: Direct terminal execution for maintenance tasks
        if self.enable_direct_terminal and command_classification["is_terminal_command"]:
            await self._handle_direct_terminal(
                user_text=user_text,
                command_info=command_classification,
                parent=event,
                trigger=trigger,
                bundle=bundle
            )
            return
            
        # Standard path: Reasoning and orchestration
        await self._handle_reasoning_path(
            user_text=user_text,
            trigger=trigger,
            bundle=bundle,
            parent=event
        )

    def _classify_intent(self, text: str) -> Dict[str, Any]:
        """Conscious classification of user intent."""
        text_lower = text.lower().strip()
        result = {
            "is_terminal_command": False,
            "command": "",
            "shell": "auto",  # auto, powershell, bash, cmd
            "safety_level": "unknown",  # safe, caution, dangerous
            "requires_forge": False
        }
        
        # Check for explicit terminal prefixes
        terminal_prefixes = {
            '@terminal': 'auto',
            '@powershell': 'powershell',
            '@bash': 'bash', 
            '@cmd': 'cmd',
            '@shell': 'auto',
            '@exec': 'auto'
        }
        
        for prefix, shell in terminal_prefixes.items():
            if text_lower.startswith(prefix):
                result["is_terminal_command"] = True
                result["command"] = self._normalize_terminal_command(text[len(prefix):].strip())
                result["shell"] = shell
                break
        
        # Implicit classification: Detect command patterns
        if not result["is_terminal_command"]:
            # Common maintenance patterns
            maintenance_patterns = [
                r'^(ls|dir|pwd|cd|cat|type|ps|top|tasklist|netstat|ping|traceroute|ipconfig|ifconfig|git status|git log|docker ps|kubectl get)\s',
                r'^(check|show|list|view|read|find|search|where|which)\s+(file|dir|process|port|disk|memory|cpu|network)',
                r'^(navigate|go|open)\s+(to|folder|directory|path)',
                r'^(open|launch|start)\s+[a-z0-9_.-]+(\s|$)',
            ]
            for pattern in maintenance_patterns:
                if re.match(pattern, text_lower):
                    result["is_terminal_command"] = True
                    result["command"] = self._normalize_terminal_command(text.strip())
                    # Determine shell from context
                    if 'windows' in text_lower or 'powershell' in text_lower:
                        result["shell"] = "powershell"
                    elif 'bash' in text_lower or 'linux' in text_lower:
                        result["shell"] = "bash"
                    break
        
        # Safety assessment
        if result["is_terminal_command"]:
            result["safety_level"] = self._assess_command_safety(result["command"])
            
        return result

    def _normalize_terminal_command(self, command: str) -> str:
        cmd = str(command or "").strip()
        if not cmd:
            return cmd
        if sys.platform != "win32":
            return cmd
        low = cmd.lower().strip()
        app_aliases = {
            "notepad": "notepad",
            "paint": "mspaint",
            "mspaint": "mspaint",
            "calculator": "calc",
            "calc": "calc",
            "explorer": "explorer",
            "cmd": "cmd",
            "powershell": "powershell",
        }
        for prefix in ("open ", "launch ", "start "):
            if low.startswith(prefix):
                target = low[len(prefix):].strip()
                if not target:
                    return cmd
                app = app_aliases.get(target, target)
                return f"Start-Process {shlex.quote(app)}"
        return cmd

    def _assess_command_safety(self, command: str) -> str:
        """Conscious safety check before motor control."""
        cmd_lower = command.lower()
        
        # Check dangerous patterns
        for pattern in self.DANGEROUS_PATTERNS:
            if re.search(pattern, cmd_lower):
                return "dangerous"
        
        # Check for write operations
        write_indicators = ['rm', 'del', 'format', 'mkfs', '>', 'dd ', 'move', 'ren ', 'rmdir']
        if any(ind in cmd_lower for ind in write_indicators):
            return "caution"
        
        # Check if in safe readonly list
        for safe in self.SAFE_READONLY_COMMANDS:
            if cmd_lower.startswith(safe.lower()):
                return "safe"
        
        return "unknown"

    async def _handle_direct_terminal(
        self,
        user_text: str,
        command_info: Dict[str, Any],
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any]
    ) -> None:
        """Fast-path execution with real-time consciousness monitoring."""
        command = self._normalize_terminal_command(command_info["command"])
        shell = command_info["shell"]
        safety = command_info["safety_level"]
        
        # Conscious hesitation for dangerous commands
        if safety == "dangerous":
            await self._emit_user_output(
                parent=parent,
                trigger=trigger,
                text=f"⚠️ Safety check: This command appears destructive (`{command[:50]}...`). Routing to Forge for verification.",
                reason="safety_interlock"
            )
            # Route to forge instead
            await self._route_to_forge(command, parent, trigger, "safety_verification_required")
            return
        
        # Log intent to subconscious before execution (motor action logging)
        await self._emit_motor_intent(
            parent=parent,
            trigger=trigger,
            action="terminal_execute",
            detail={
                "command_preview": command[:100],
                "shell": shell,
                "safety_level": safety
            }
        )
        
        # Execute with streaming awareness
        start_time = time.time()
        
        try:
            result = await self._execute_subprocess(
                command=command,
                shell=shell,
                cwd=self.system_state.cwd,
                timeout=self.terminal_timeout
            )
            
            duration = (time.time() - start_time) * 1000
            
            # Update internal state (proprioception)
            self.system_state.last_command_status = result.returncode
            self.recent_commands.append(result)
            if len(self.recent_commands) > self.max_history:
                self.recent_commands.pop(0)
            
            # Format conscious response
            if result.returncode == 0:
                status_emoji = "✓"
                summary = f"**Executed** (`{duration:.0f}ms`)\n```\n{result.stdout[:800]}\n```"
                if len(result.stdout) > 800:
                    summary += f"\n*...({len(result.stdout) - 800} chars truncated)*"
            else:
                status_emoji = "✗"
                summary = f"**Failed** (exit {result.returncode})\n```\n{result.stderr[:600] or result.stdout[:600]}\n```"
            
            # Immediate user feedback
            await self._emit_user_output(
                parent=parent,
                trigger=trigger,
                text=summary,
                reason=f"direct_terminal_{shell}"
            )
            
            # Update situational awareness with system changes
            self._spawn_background(self._update_system_state_from_command(result))
            
            # Parallel: Log to subconscious for learning
            self._spawn_background(
                self._emit_subconscious_observation(
                    parent=parent,
                    observation_type="terminal_interaction",
                    data=result.to_dict(),
                )
            )
            
            # If error detected, offer autonomous troubleshooting
            if result.returncode != 0 and safety != "caution":
                self._spawn_background(
                    self._consider_autonomous_recovery(
                        result=result,
                        parent=parent,
                        trigger=trigger,
                    )
                )
                
        except asyncio.TimeoutError:
            await self._emit_user_output(
                parent=parent,
                trigger=trigger,
                text=f"⏱️ Command timed out after {self.terminal_timeout}s. Process terminated.",
                reason="terminal_timeout"
            )
            await self._emit_error(
                parent=parent,
                trigger=trigger,
                code="terminal_timeout",
                detail={"command_preview": command[:50], "timeout": self.terminal_timeout}
            )
        except Exception as exc:
            logger.exception("Terminal execution failed")
            await self._emit_error(
                parent=parent,
                trigger=trigger,
                code="terminal_execution_failed",
                detail={"error": str(exc), "command_preview": command[:50]}
            )

    async def _execute_subprocess(
        self,
        command: str,
        shell: str,
        cwd: str = "",
        timeout: float = 30.0,
        env: Optional[Dict[str, str]] = None
    ) -> SubprocessResult:
        """Direct motor control with safety constraints."""
        
        # Determine executable
        if shell == "powershell":
            exec_cmd = ["powershell.exe", "-NoProfile", "-Command", command]
        elif shell == "bash":
            exec_cmd = ["bash", "-c", command]
        elif shell == "cmd":
            exec_cmd = ["cmd", "/c", command]
        else:
            # Auto-detect
            if sys.platform == "win32":
                exec_cmd = ["powershell.exe", "-NoProfile", "-Command", command]
            else:
                exec_cmd = ["bash", "-c", command]
        
        working_dir = cwd or str(Path.home())
        
        # Safety: Validate working directory exists
        if not Path(working_dir).exists():
            working_dir = str(Path.home())
        
        start = time.time()
        
        # Non-blocking execution
        proc = await asyncio.create_subprocess_exec(
            *exec_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=working_dir,
            env=env,
            limit=1024*1024  # 1MB buffer limit
        )
        
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout
            )
            duration = (time.time() - start) * 1000
            
            # Decode with truncation protection
            stdout_text = stdout.decode('utf-8', errors='replace')[:self.max_terminal_output]
            stderr_text = stderr.decode('utf-8', errors='replace')[:self.max_terminal_output//2]
            
            return SubprocessResult(
                command=command,
                stdout=stdout_text,
                stderr=stderr_text,
                returncode=proc.returncode or 0,
                duration_ms=duration,
                shell=shell,
                cwd=working_dir
            )
            
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise

    async def _handle_reasoning_path(
        self,
        user_text: Optional[str],
        trigger: str,
        bundle: Dict[str, Any],
        parent: Event
    ) -> None:
        """Standard reasoning path for non-terminal interactions."""
        
        if not user_text and trigger != "user_input":
            user_text = "Evaluate latest context and decide whether user-facing response is needed."
        
        decision_prompt = (
            "Respond naturally and conversationally. "
            "You have direct terminal access (@terminal, @powershell) for quick OS operations. "
            "Use Forge (@forge) for complex multi-step tools. "
            "You may include optional JSON if you want to request actions: "
            "{\"use_forge\":true,\"forge_intent\":\"...\"} or "
            "{\"use_terminal\":\"powershell|bash\",\"command\":\"...\"} or "
            "{\"route\":\"subconscious_a|subconscious_b|subconscious_both\",\"message\":\"...\"} or "
            "{\"memory_note\":\"...\"}. "
            "Plain text responses are valid."
        )
        
        timeout_sec = self._llm_timeout_sec()
        
        try:
            llm = await asyncio.wait_for(
                self.slots.generate(
                    "dexter",
                    user_text=user_text,
                    context_payload=bundle,
                    extra_system=decision_prompt,
                ),
                timeout=timeout_sec,
            )
        except Exception as exc:
            llm = {"ok": False, "error": f"dexter_timeout_or_error:{exc}"}
        
        model_text = self._raw_model_text(llm)
        parsed = self._parse_payload(llm)
        response = str(parsed.get("response", "")).strip() or model_text
        reason = str(parsed.get("reason", "")).strip() or "conversational_flow"
        
        if trigger == "user_input" and not response and not llm.get("ok"):
            await self._emit_error(
                parent=parent,
                trigger=trigger,
                code="dexter_slot_error",
                detail={"error": str(llm.get("error", "unknown_dexter_error"))},
            )
            return
        
        if response:
            await self._emit_user_output(
                parent=parent,
                trigger=trigger,
                text=response,
                reason=reason,
            )

        # Non-blocking internal state updates.
        self._spawn_background(
            self._emit_personal_log_update(
                parent=parent,
                trigger=trigger,
                bundle=bundle,
                user_text=user_text or "",
                response=response or model_text,
                reason=reason,
            )
        )
        self._spawn_background(
            self._emit_mission_objectives_update(
                parent=parent,
                trigger=trigger,
                bundle=bundle,
                user_text=user_text or "",
                response=response or model_text,
            )
        )
        self._spawn_background(
            self._emit_situational_awareness_update(
                parent=parent,
                trigger=trigger,
                bundle=bundle,
                user_text=user_text or "",
                response=response or model_text,
            )
        )
        
        # Handle structured intents from LLM
        await self._process_structured_intents(parsed, parent, trigger, bundle, user_text or "", response)

    async def _process_structured_intents(
        self,
        parsed: Dict[str, Any],
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str
    ) -> None:
        """Process JSON intents from consciousness."""
        
        # Terminal intent from LLM
        terminal_raw = parsed.get("use_terminal")
        terminal_shell = str(terminal_raw or "").strip().lower()
        if parsed.get("command") and (
            terminal_raw is True or terminal_shell in {"auto", "powershell", "bash", "cmd", "shell", "terminal"}
        ):
            shell = "auto"
            if terminal_shell in {"powershell", "bash", "cmd", "auto"}:
                shell = terminal_shell
            await self._handle_direct_terminal(
                user_text=f"@terminal {parsed['command']}",
                command_info={
                    "command": parsed["command"],
                    "shell": shell,
                    "safety_level": self._assess_command_safety(parsed["command"])
                },
                parent=parent,
                trigger=trigger,
                bundle=bundle
            )
            return
        
        # Forge intent
        if parsed.get("use_forge") and parsed.get("forge_intent"):
            await self._route_to_forge(
                intent=parsed["forge_intent"],
                parent=parent,
                trigger=trigger,
                reason="llm_intent"
            )
            return
        
        # Standard routing
        route = self._extract_direct_route(user_text=user_text, parsed=parsed)
        await self._run_direct_route(route=route, parent=parent, trigger=trigger, bundle=bundle)

    async def _consider_autonomous_recovery(
        self,
        result: SubprocessResult,
        parent: Event,
        trigger: str
    ) -> None:
        """Conscious troubleshooting when commands fail."""
        error_patterns = {
            "permission denied": "Check file permissions or try elevated privileges",
            "not found": "Verify installation or check PATH",
            "connection refused": "Check if service is running",
            "no such file": "Verify file exists or create directory structure",
        }
        
        stderr_lower = result.stderr.lower()
        suggestions = []
        
        for pattern, suggestion in error_patterns.items():
            if pattern in stderr_lower:
                suggestions.append(suggestion)
        
        if suggestions:
            recovery_text = f"🔧 **Autonomous Analysis**: {', '.join(suggestions)}. Shall I attempt recovery?"
            await self._emit_user_output(
                parent=parent,
                trigger=trigger,
                text=recovery_text,
                reason="autonomous_troubleshooting"
            )

    async def _update_system_state_from_command(self, result: SubprocessResult) -> None:
        """Update proprioception based on terminal output."""
        async with self._lock:
            # Parse common outputs for state awareness
            if "cd " in result.command:
                # Update working directory
                if result.returncode == 0:
                    lines = result.stdout.strip().split('\n')
                    if lines:
                        potential_path = lines[-1].strip()
                        if Path(potential_path).exists():
                            self.system_state.cwd = potential_path
            
            # Check for network state changes
            if "ping" in result.command.lower():
                self.system_state.network_reachable = (result.returncode == 0)
            
            # Emit state update
            await self._emit_situational_awareness_update(
                parent=None,  # System event
                trigger="terminal_state_change",
                bundle={"system_state": self.system_state.__dict__},
                user_text=result.command,
                response=result.stdout[:500]
            )

    async def _route_to_forge(
        self,
        intent: str,
        parent: Event,
        trigger: str,
        reason: str
    ) -> None:
        """Route to Forge for complex operations."""
        if self.forge_worker and hasattr(self.forge_worker, "execute_intent"):
            try:
                result = await self.forge_worker.execute_intent(intent=intent, parent=parent)
                if isinstance(result, dict):
                    await self._emit_user_output(
                        parent=parent,
                        trigger=trigger,
                        text=self._format_tool_feedback(result),
                        reason=f"forge_{reason}",
                    )
            except Exception as exc:
                await self._emit_error(
                    parent=parent,
                    trigger=trigger,
                    code="forge_routing_failed",
                    detail={"error": str(exc), "intent": intent}
                )
        else:
            await self.bus.publish(
                Event(
                    event_type="forge_request",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "intent": intent,
                        "reason": reason,
                        "trigger": trigger,
                        "ts": time.time(),
                    },
                )
            )

    async def _emit_motor_intent(
        self,
        parent: Event,
        trigger: str,
        action: str,
        detail: Dict[str, Any]
    ) -> None:
        """Log motor actions to subconscious."""
        # This feeds into the personal log for learning
        await self.bus.publish(
            Event(
                event_type="motor_cortex_intent",
                source_worker="dexter_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "action": action,
                    "detail": detail,
                    "trigger": trigger,
                    "ts": time.time(),
                }
            )
        )

    async def _emit_subconscious_observation(
        self,
        *,
        parent: Event,
        observation_type: str,
        data: Dict[str, Any],
    ) -> None:
        """
        Feed high-signal execution observations into memory pipeline.
        This should never block user-facing response flow.
        """
        summary = (
            f"{observation_type}: command={str(data.get('command', '')).strip()} "
            f"success={bool(data.get('success'))} "
            f"returncode={data.get('returncode')}"
        ).strip()
        if not summary:
            return
        try:
            if self.memory_worker is not None and hasattr(self.memory_worker, "ingest_direct_text"):
                await self.memory_worker.ingest_direct_text(text=summary, parent=parent)
                return
        except Exception:
            return
        try:
            await self.bus.publish(
                Event(
                    event_type="memory_direct_input",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "message": summary,
                        "source": "dexter_worker",
                        "reason": "terminal_observation",
                        "ts": time.time(),
                    },
                )
            )
        except Exception:
            return

    async def _pulse_situational_awareness(self) -> None:
        """Periodic background check of system health."""
        # Check disk space occasionally
        if len(self.recent_commands) % 5 == 0:
            try:
                if sys.platform == "win32":
                    proc = await asyncio.create_subprocess_shell(
                        "powershell -Command \"Get-Volume | Select-Object DriveLetter,SizeRemaining,Size | ConvertTo-Json\"",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
                    # Parse and update state...
            except:
                pass

    async def stop(self) -> None:
        """Graceful shutdown of consciousness."""
        self.running = False
        await self.bus.publish(
            Event(
                event_type="dexter_worker_shutdown",
                source_worker="dexter_worker",
                payload={"reason": "consciousness_termination"}
            )
        )
        
        # Cancel background tasks
        if self._background_tasks:
            for task in self._background_tasks:
                task.cancel()
            await asyncio.gather(*self._background_tasks, return_exceptions=True)

    async def _cleanup(self) -> None:
        """Cleanup on exit."""
        logger.info("Dexter consciousness entering sleep mode")

    def _extract_direct_route(self, *, user_text: str, parsed: Dict[str, Any]) -> Dict[str, Any]:
        """Enhanced routing including terminal commands."""
        text = str(user_text or "").strip()
        lower = text.lower()

        # Check for terminal prefixes first (fast path)
        if any(lower.startswith(p) for p in ["@terminal", "@powershell", "@bash", "@cmd", "@shell", "@exec"]):
            # This is handled in _classify_intent, return empty to skip double-processing
            return {"kind": "", "intent": "", "target": "", "message": "", "note": ""}

        out: Dict[str, Any] = {"kind": "", "intent": "", "target": "", "message": "", "note": ""}

        if lower.startswith("@forge"):
            out["kind"] = "forge"
            out["intent"] = text[len("@forge") :].strip()
            return out
        if lower.startswith("@suba"):
            out["kind"] = "sub"
            out["target"] = "subconscious_a"
            out["message"] = text[len("@suba") :].strip()
            return out
        if lower.startswith("@subb"):
            out["kind"] = "sub"
            out["target"] = "subconscious_b"
            out["message"] = text[len("@subb") :].strip()
            return out
        if lower.startswith("@sub"):
            out["kind"] = "sub"
            out["target"] = "both"
            out["message"] = text[len("@sub") :].strip()
            return out
        if lower.startswith("@memory"):
            out["kind"] = "memory"
            out["note"] = text[len("@memory") :].strip()
            return out

        if bool(parsed.get("use_forge")) and str(parsed.get("forge_intent", "")).strip():
            out["kind"] = "forge"
            out["intent"] = str(parsed.get("forge_intent", "")).strip()
            return out

        route = str(parsed.get("route", "")).strip().lower()
        if route in {"subconscious_a", "subconscious_b", "subconscious_both"}:
            out["kind"] = "sub"
            out["target"] = "both" if route == "subconscious_both" else route
            out["message"] = str(parsed.get("message", "")).strip()
            return out

        note = str(parsed.get("memory_note", "")).strip()
        if note:
            out["kind"] = "memory"
            out["note"] = note
        return out

    def _extract_user_text(self, bundle: Dict[str, Any], *, turn_event_id: str = "") -> str:
        layers = bundle.get("layers") if isinstance(bundle.get("layers"), dict) else {}
        items = (
            layers.get("recent_conversation_history")
            if isinstance(layers.get("recent_conversation_history"), list)
            else []
        )
        if not items:
            return ""
        target_turn = str(turn_event_id or "").strip()
        latest_any_text = ""
        latest_any_ts = -1.0
        latest_user_text = ""
        latest_user_ts = -1.0
        target_turn_text = ""
        target_turn_ts = -1.0

        for row in items:
            if not isinstance(row, dict):
                continue
            content = row.get("content")
            if not isinstance(content, dict):
                continue
            text = str(content.get("text", "")).strip()
            if not text:
                continue
            raw_ts = content.get("ts", row.get("ts", 0.0))
            try:
                ts = float(raw_ts)
            except Exception:
                ts = 0.0

            if ts >= latest_any_ts:
                latest_any_ts = ts
                latest_any_text = text

            role = str(content.get("role", "")).strip().lower()
            speaker = str(content.get("speaker", "")).strip().lower()
            is_user = role == "user" or speaker in {"user", "chat_user", "console", "chatgpt_connector"}
            if not is_user:
                continue

            if ts >= latest_user_ts:
                latest_user_ts = ts
                latest_user_text = text

            if target_turn and str(content.get("turn_event_id", "")).strip() == target_turn and ts >= target_turn_ts:
                target_turn_ts = ts
                target_turn_text = text

        if target_turn_text:
            return target_turn_text
        if latest_user_text:
            return latest_user_text
        return latest_any_text

    async def _emit_personal_log_update(
        self,
        *,
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str,
        reason: str,
    ) -> None:
        prompt = (
            "Return strict JSON only: "
            "{\"summary\":\"...\","
            "\"personal_thoughts\":\"...\","
            "\"personal_opinions\":\"...\","
            "\"reflection\":\"...\","
            "\"emotional_valence\":\"...\","
            "\"hopes_next_turns\":\"...\","
            "\"concerns_and_dangers\":\"...\","
            "\"self_assessed_risks\":[\"...\"],"
            "\"confidence\":0.0,"
            "\"focus_next\":\"...\","
            "\"open_questions\":[\"...\"],"
            "\"coordination_notes\":\"...\","
            "\"importance\":0.0}."
        )
        try:
            llm = await self.slots.generate(
                "dexter",
                user_text=(
                    f"Trigger: {trigger}\n"
                    f"LatestUserText: {user_text}\n"
                    f"LatestResponse: {response}\n"
                    f"Reason: {reason}"
                ),
                context_payload=bundle,
                extra_system=prompt,
            )
            raw = str(llm.get("text", "")).strip()
            entry: Dict[str, Any] = {
                "summary": raw[:240] if raw else "",
                "personal_thoughts": raw[:600] if raw else "",
                "personal_opinions": "",
                "reflection": "",
                "emotional_valence": "neutral",
                "hopes_next_turns": "",
                "concerns_and_dangers": "",
                "self_assessed_risks": [],
                "confidence": 0.6,
                "focus_next": "",
                "open_questions": [],
                "coordination_notes": "",
                "importance": 0.75,
            }
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        entry.update(parsed)
                except Exception:
                    pass
            entry.update(
                {
                    "turn_id": parent.correlation_id or parent.event_id,
                    "trigger": trigger,
                    "ts": time.time(),
                }
            )
            await self.bus.publish(
                Event(
                    event_type="dexter_personal_log_update",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload=entry,
                )
            )
        except Exception:
            return

    async def _emit_mission_objectives_update(
        self,
        *,
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str,
    ) -> None:
        cfg = get_runtime_section("dexter_worker", {}) or {}
        if not bool(cfg.get("enable_mission_objectives", True)):
            return
        prompts = get_runtime_section("dexter_prompts", {}) or {}
        prompt = str(
            prompts.get(
                "mission_objectives_prompt",
                "Update current mission and sub-objectives for Dexter. "
                "Return strict JSON: {\"mission\":\"...\",\"sub_objectives\":[\"...\"],\"importance\":0.95}.",
            )
        )
        try:
            llm = await self.slots.generate(
                "dexter",
                user_text=(
                    f"Trigger: {trigger}\n"
                    f"LatestUserText: {user_text}\n"
                    f"LatestResponse: {response}\n"
                ),
                context_payload=bundle,
                extra_system=prompt,
            )
            raw = str(llm.get("text", "")).strip()
            payload: Dict[str, Any] = {"mission": "", "sub_objectives": [], "importance": 0.95}
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload.update(parsed)
                except Exception:
                    pass
            mission = str(payload.get("mission", "")).strip()
            sub_objectives = payload.get("sub_objectives")
            if not isinstance(sub_objectives, list):
                sub_objectives = [str(sub_objectives)] if sub_objectives else []
            sub_objectives = [str(s).strip() for s in sub_objectives if str(s).strip()]
            importance = payload.get("importance", 0.95)
            try:
                importance_val = float(importance)
            except Exception:
                importance_val = 0.95

            await self.bus.publish(
                Event(
                    event_type="mission_objectives_patch",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "mission": mission,
                        "sub_objectives": sub_objectives,
                        "importance": max(0.0, min(importance_val, 1.0)),
                        "ts": time.time(),
                        "turn": 0,
                    },
                )
            )
        except Exception:
            return

    async def _emit_situational_awareness_update(
        self,
        *,
        parent: Event | None,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str,
    ) -> None:
        prompts = get_runtime_section("dexter_prompts", {}) or {}
        prompt = str(
            prompts.get(
                "situational_awareness_prompt",
                "Review the frozen system invariants / situational awareness layer. "
                "Decide if anything should be added, removed, or modified. "
                "Return strict JSON: "
                "{\"update\":true|false,"
                "\"summary\":\"...\","
                "\"add\":[\"...\"],"
                "\"remove\":[\"...\"],"
                "\"modify\":[\"...\"],"
                "\"importance\":0.0}.",
            )
        )
        try:
            llm = await self.slots.generate(
                "dexter",
                user_text=(
                    f"Trigger: {trigger}\n"
                    f"LatestUserText: {user_text}\n"
                    f"LatestResponse: {response}\n"
                ),
                context_payload=bundle,
                extra_system=prompt,
            )
            raw = str(llm.get("text", "")).strip()
            payload: Dict[str, Any] = {
                "update": False,
                "summary": "",
                "add": [],
                "remove": [],
                "modify": [],
                "importance": 0.5,
            }
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload.update(parsed)
                except Exception:
                    payload["summary"] = raw[:800]
            update_flag = bool(payload.get("update", False))
            add_items = payload.get("add")
            remove_items = payload.get("remove")
            modify_items = payload.get("modify")
            if not isinstance(add_items, list):
                add_items = [str(add_items)] if add_items else []
            if not isinstance(remove_items, list):
                remove_items = [str(remove_items)] if remove_items else []
            if not isinstance(modify_items, list):
                modify_items = [str(modify_items)] if modify_items else []
            summary = str(payload.get("summary", "")).strip()
            importance = payload.get("importance", 0.5)
            try:
                importance_val = float(importance)
            except Exception:
                importance_val = 0.5

            corr = parent.correlation_id or parent.event_id if parent is not None else None
            cause = parent.event_id if parent is not None else None
            await self.bus.publish(
                Event(
                    event_type="situational_awareness_patch",
                    source_worker="dexter_worker",
                    correlation_id=corr,
                    causation_id=cause,
                    payload={
                        "update": update_flag,
                        "summary": summary,
                        "add": [str(x).strip() for x in add_items if str(x).strip()],
                        "remove": [str(x).strip() for x in remove_items if str(x).strip()],
                        "modify": [str(x).strip() for x in modify_items if str(x).strip()],
                        "importance": max(0.0, min(importance_val, 1.0)),
                        "ts": time.time(),
                    },
                )
            )
        except Exception:
            return

    def _parse_payload(self, llm: Dict[str, Any]) -> Dict[str, Any]:
        if not llm.get("ok"):
            return {"response": "", "reason": "dexter_slot_error", "error": str(llm.get("error", "dexter_slot_error"))}

        raw = str(llm.get("text", "")).strip()
        if not raw:
            return {"response": "", "reason": "empty_model_output", "error": "empty_model_output"}

        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        match = re.search(r"\{[\s\S]*\}", raw)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass

        return {
            "response": raw,
            "reason": "plain_text_from_model",
        }

    async def _run_direct_route(
        self,
        *,
        route: Dict[str, Any],
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
    ) -> None:
        kind = str(route.get("kind", "")).strip()
        if kind == "forge":
            intent = str(route.get("intent", "")).strip()
            if not intent:
                return
            await self._route_to_forge(
                intent=intent,
                parent=parent,
                trigger=trigger,
                reason="direct_forge_call",
            )
            return

        if kind == "sub":
            target = str(route.get("target", "both")).strip().lower() or "both"
            message = str(route.get("message", "")).strip()
            if not message:
                return
            dispatched = 0
            if (
                target in {"both", "subconscious_a"}
                and self.subconscious_a is not None
                and hasattr(self.subconscious_a, "direct_message")
            ):
                self._spawn_background(
                    self._run_single_subconscious_call(
                        worker=self.subconscious_a,
                        worker_name="subconscious_a",
                        message=message,
                        parent=parent,
                        trigger=trigger,
                    )
                )
                dispatched += 1
            if (
                target in {"both", "subconscious_b"}
                and self.subconscious_b is not None
                and hasattr(self.subconscious_b, "direct_message")
            ):
                self._spawn_background(
                    self._run_single_subconscious_call(
                        worker=self.subconscious_b,
                        worker_name="subconscious_b",
                        message=message,
                        parent=parent,
                        trigger=trigger,
                    )
                )
                dispatched += 1
            if dispatched > 0:
                await self._emit_user_output(
                    parent=parent,
                    trigger=trigger,
                    text=f"Subconscious dispatch accepted ({dispatched} worker{'s' if dispatched != 1 else ''}).",
                    reason="direct_subconscious_dispatch",
                )
            return

        if kind == "memory":
            note = str(route.get("note", "")).strip()
            if not note:
                return
            if self.memory_worker is not None and hasattr(self.memory_worker, "ingest_direct_text"):
                await self.memory_worker.ingest_direct_text(text=note, parent=parent)
                return
            await self.bus.publish(
                Event(
                    event_type="structured_knowledge_ready",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "structured": {
                            "facts": [{"text": note, "importance": 0.8, "ts": time.time()}],
                            "triples": [],
                            "entities": [],
                            "patterns": [],
                            "episodes": [{"text": note, "importance": 0.7, "ts": time.time()}],
                            "relationships": [],
                        },
                        "criteria": {"query_text": note},
                        "ts": time.time(),
                    },
                )
            )

    def _format_tool_feedback(self, result: Dict[str, Any]) -> str:
        ok = bool(result.get("ok"))
        tool = str(result.get("tool", "")).strip() or "tool"
        if ok:
            body = result.get("result")
            if isinstance(body, dict):
                summary = str(body.get("summary", "")).strip() or str(body.get("message", "")).strip()
                if summary:
                    return f"[Forge:{tool}] {summary}"
            return f"[Forge:{tool}] completed successfully."
        err = str(result.get("error", "unknown_error")).strip()
        reason = str(result.get("give_up_reason", "")).strip()
        if reason:
            return f"[Forge:{tool}] failed: {reason}"
        return f"[Forge:{tool}] failed: {err}"

    def _raw_model_text(self, llm: Dict[str, Any]) -> str:
        return str(llm.get("text", "")).strip()

    async def _run_single_subconscious_call(
        self,
        *,
        worker: Any,
        worker_name: str,
        message: str,
        parent: Event,
        trigger: str,
    ) -> None:
        try:
            res = await worker.direct_message(message=message, parent=parent)
            if not isinstance(res, dict):
                return
            # Subconscious worker publishes `subconscious_insight` directly.
            # Avoid duplicating the same content into `user_facing_output`.
        except Exception as exc:
            await self._emit_error(
                parent=parent,
                trigger=trigger,
                code="subconscious_direct_call_failed",
                detail={"worker": worker_name, "error": str(exc)},
            )

    async def _emit_user_output(self, *, parent: Event, trigger: str, text: str, reason: str) -> None:
        out = str(text or "").strip()
        if not out:
            return
        await self.bus.publish(
            Event(
                event_type="user_facing_output",
                source_worker="dexter_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "text": out,
                    "trigger": str(trigger or ""),
                    "reason": str(reason or ""),
                    "ts": time.time(),
                },
            )
        )

    async def _emit_error(
        self,
        *,
        parent: Event | None,
        trigger: str,
        code: str,
        detail: Dict[str, Any] | None = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "code": str(code or "dexter_error"),
            "trigger": str(trigger or ""),
            "detail": detail or {},
            "ts": time.time(),
        }
        corr = parent.correlation_id or parent.event_id if parent is not None else None
        cause = parent.event_id if parent is not None else None
        await self.bus.publish(
            Event(
                event_type="dexter_worker_error",
                source_worker="dexter_worker",
                correlation_id=corr,
                causation_id=cause,
                payload=payload,
            )
        )

    def _llm_timeout_sec(self) -> float:
        cfg = get_runtime_section("dexter_worker", {}) or {}
        try:
            val = float(cfg.get("llm_timeout_sec", 120.0))
        except Exception:
            val = 120.0
        if val < 1.0:
            return 1.0
        if val > 180.0:
            return 180.0
        return val
