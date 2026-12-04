import logging
from copy import deepcopy
from typing import Any, ClassVar

from lumora.elements.agents.config import AgentConfig
from lumora.elements.agents.constants import StrategyType
from lumora.elements.agents.execution import ExecutionMode
from lumora.elements.agents.hitl_config import HITLHandlerConfig
from lumora.elements.behaviors.agent_capable import AgentCapableMixin
from lumora.elements.behaviors.hitl_capable import HITLCapableMixin
from lumora.elements.behaviors.llm_capable import LlmCapableMixin
from lumora.elements.behaviors.retriever_capable import RetrieverCapableMixin
from lumora.elements.messaging.domain.messages import ChatMessage, Role
from lumora.elements.node import BaseNode
from lumora.elements.ports.tool import BaseTool
from lumora.elements.ports.tool_provider import ToolProvider
from lumora.elements.tools.config import ExecutorConfig
from lumora.elements.workloads.domain import AgentResult, Task
from lumora.programs.graph.capabilities.messaging import GraphMessagingMixin
from lumora.programs.graph.capabilities.workloads import GraphWorkloadMixin
from lumora.programs.graph.state.state_view import StateView
from lumora.sdk import ToolDefinition as SdkToolDefinition
from lumora.sdk import ToolSource
from lumora.services.interactions.tools.models import HITLMode, ToolAccessMode
from plugins.mas.elements.builtin.retriever import RetrieverTool
from plugins.mas.elements.builtin.time import GetCurrentTimeTool

logger = logging.getLogger(__name__)


class _ToolSourceBaseTool(BaseTool):
    """Executable BaseTool adapter delegating directly to a lumora.sdk.ToolSource."""

    def __init__(self, source: ToolSource, definition: SdkToolDefinition) -> None:
        self._source = source
        self.name = definition.name
        self.description = definition.description or definition.name
        self.args_schema = dict(definition.input_schema)
        self.access_mode = ToolAccessMode.WRITE

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        result = await self._source.call_tool(self.name, kwargs)
        if result.is_error:
            raise RuntimeError(result.error_message or f"Tool {self.name!r} failed")
        return result.output


class CustomAgentNode(
    GraphWorkloadMixin,
    GraphMessagingMixin,
    AgentCapableMixin,
    LlmCapableMixin,
    RetrieverCapableMixin,
    HITLCapableMixin,
    BaseNode,
):
    """
    CustomAgentNode with SOLID workload architecture integration.

    Features:
    - Uses new focused workload services (threads, workspaces, work_plans)
    - Processes work using workspace conversation context
    - Intelligent response routing based on task.should_respond
    - Clean service-based architecture for all workload operations
    - Comprehensive task and result tracking in workspace
    - Automatic builtin tools (time, etc.)
    """

    READS: ClassVar[set[str]] = set()
    WRITES: ClassVar[set[str]] = set()

    def __init__(
        self,
        *,
        llm: Any,
        retriever: Any = None,
        tools: list[BaseTool] = None,
        system_message: str = "",
        mcp_providers: list[ToolProvider] = None,
        max_rounds: int | None = 15,
        strategy_type: str = StrategyType.REACT.value,
        include_builtin_tools: bool = True,
        hitl_mode: HITLMode = HITLMode.SKIP,
        execution_holder=None,
        **kwargs: Any,
    ):
        super().__init__(
            llm=llm,
            retriever=retriever,
            system_message=system_message,
            hitl_mode=hitl_mode,
            execution_holder=execution_holder,
            **kwargs,
        )
        self.mcp_providers = mcp_providers or []
        self.max_rounds = max_rounds
        self.strategy_type = strategy_type

        self._domain_tools = tools or []
        self._include_builtin_tools = include_builtin_tools
        self.tools = []

    async def run(self, state: StateView) -> StateView:
        """Main entry point - process all incoming TaskPackets."""

        # Build complete tools list (domain + builtin + mcp)
        self.tools = await self._get_all_tools()

        # Process all incoming packets
        await self.process_packets()
        return state

    # ========== BUILTIN TOOLS (SOLID) ==========

    async def _get_all_tools(self) -> list[BaseTool]:
        """
        Combine all tools: domain tools + builtin tools + MCP tools.

        SOLID Design:
        - Single Responsibility: Each tool type managed separately
        - Open/Closed: Easy to add new builtin tools
        - Dependency Inversion: Tools depend on abstractions (lambdas)
        """
        all_tools = []

        # 1. Domain-specific tools (from configuration)
        all_tools.extend(self._domain_tools)

        # 2. Built-in tools (if enabled)
        if self._include_builtin_tools:
            all_tools.extend(self._create_builtin_tools())

        # 3. MCP tools from all providers via ToolSource
        for provider in self.mcp_providers:
            if isinstance(provider, ToolSource):
                for tool_def in await provider.list_tools():
                    all_tools.append(_ToolSourceBaseTool(provider, tool_def))
            else:
                all_tools.extend(await provider.get_tools())

        return all_tools

    def _create_builtin_tools(self) -> list[BaseTool]:
        """
        Create built-in tools with dependency injection.

        Pattern follows OrchestratorPhaseProvider design:
        - Tools initialized with clean lambda dependencies
        - No hard dependencies on node internals
        - Easy to test and mock

        Returns:
            List of initialized builtin tools
        """
        builtin_tools = []

        # Time tool (no dependencies needed)
        builtin_tools.append(GetCurrentTimeTool())

        # Retriever as tool (if available)
        # Allows agent to decide when to retrieve context
        if self.retriever is not None:
            builtin_tools.append(RetrieverTool(self.retriever))

        return builtin_tools

    # ========== TASK PROCESSING ==========

    async def handle_task_packet(self, packet) -> None:
        """
        Process work using workspace conversation context.

        SOLID Architecture Flow:
        1. Record task in workspace (self.workspaces.add_task)
        2. Build conversation context (self.workspaces.get_recent_messages + results)
        3. Process with LLM using agent execution system
        4. Add agent result to workspace (self.workspaces.add_result)
        5. Route response based on task.should_respond
        """
        try:
            # Extract and mark task as processed
            task = packet.extract_task()
            task.mark_processed(self.uid)

            # Record task in workspace for tracking
            if task.thread_id:
                self.workspaces.add_task(task.thread_id, task)

            # 1. Build conversation context
            conversation_context = self._build_conversation_context(task)

            # 2. Process with LLM - returns result dict
            execution_result = await self._process_with_llm(conversation_context)

            # 3. Create agent result from execution result
            agent_result = self._create_agent_result(execution_result)

            # 4. Add agent result to workspace
            if task.thread_id:
                self._add_agent_result_to_workspace(task.thread_id, agent_result)

            # 5. Route response using agent result
            self._route_response(task, agent_result, packet)

            logger.debug("CustomAgent %s: processed task, added result to workspace", self.uid)

        except Exception as e:
            logger.error("CustomAgent %s: error processing task: %s", self.uid, e)
            error_result = AgentResult(
                content=f"Error processing task: {str(e)}",
                agent_id=self.uid,
                agent_name=self.display_name,
                success=False,
                error=str(e),
            )
            if task.thread_id:
                self._add_agent_result_to_workspace(task.thread_id, error_result)
            self._route_response(task, error_result, packet)

    def _build_conversation_context(self, task: Task) -> list[ChatMessage]:
        """
        Build conversation context:
        1. Get workspace conversation history
        2. Add system message if configured
        3. Add agent results context
        4. Add current task with retriever context if available
        """
        context_messages = []

        # 1. Get workspace conversation history
        if task.thread_id:
            workspace_messages = self.workspaces.get_recent_messages(task.thread_id, 20)
            context_messages.extend(deepcopy(workspace_messages))

        # 2. Pop the user prompt from the end if it matches the task
        #    (we re-add it at the very end to guarantee ordering)
        if (
            context_messages
            and hasattr(context_messages[-1], "role")
            and context_messages[-1].role == Role.USER
            and context_messages[-1].content == task.content
        ):
            context_messages.pop()

        # 3. Add agent results context
        agent_results_context = self._build_agent_results_context(task.thread_id)
        if agent_results_context:
            context_messages.append(agent_results_context)

        # 4. User prompt is always last
        context_messages.append(ChatMessage(role=Role.USER, content=task.content))

        return context_messages

    def _build_agent_results_context(self, thread_id: str) -> ChatMessage | None:
        """Build agent results context from workspace."""
        if not thread_id:
            return None

        workspace_results = self.workspaces.get_results(thread_id)

        if not workspace_results:
            return None

        # Focus on agent results - organized by agent name in order
        results_text = "PREVIOUS AGENT RESULTS:\n"
        for i, result in enumerate(workspace_results, 1):
            results_text += f"{i}. {result.agent_name}: {result.content}\n"

        return ChatMessage(role=Role.USER, content=results_text)

    async def _process_with_llm(self, conversation_context: list[ChatMessage]) -> dict[str, Any]:
        """
        Process conversation with LLM (with optional tools).

        Returns:
            Dict with keys: output, success, error, reasoning, metadata, metrics
        """
        if self.tools:
            # Use new agent execution system
            strategy = self.create_strategy(
                tools=self.tools,
                strategy_type=self.strategy_type,
                system_message=self.system_message,
                max_steps=self.max_rounds,
            )

            hitl_active = self._should_activate_hitl()
            mode = ExecutionMode.HITL if hitl_active else ExecutionMode.AUTO

            hitl_config = None
            if hitl_active:
                hitl_config = HITLHandlerConfig(
                    gate=self._approval_gate,
                    policy=self._approval_policy,
                    tool_registry={t.name: t for t in self.tools},
                    node_uid=self.uid,
                    node_display_name=self.display_name,
                    session_id=self.hitl_session_id,
                )
                logger.info(
                    "HITL: CustomAgentNode '%s' using HITL execution mode "
                    "(hitl_mode=%s) with %d tools",
                    self.uid,
                    self._hitl_mode.value,
                    len(self.tools),
                )

            config = AgentConfig(
                execution_mode=mode,
                executor_config=ExecutorConfig.create_balanced(),
                hitl_config=hitl_config,
            )

            result = await self.run_agent(
                messages=conversation_context, strategy=strategy, config=config
            )

            # Return result dict as-is (contains success, error, output, etc.)
            return result
        else:
            # No tools - use basic chat
            assistant_msg = await self.chat(conversation_context)
            # Create a result dict that matches run_agent format
            return {
                "success": True,
                "output": assistant_msg.content,
                "error": None,
                "reasoning": "",
                "metadata": {},
                "metrics": {},
            }

    def _route_response(self, task: Task, agent_result: AgentResult, original_packet) -> None:
        """
        Agent Decision Logic:
        ┌─────────────────┐
        │ Custom Agent    │  IF task.should_respond == True:
        │                 │
        │ ┌─────────────┐ │    Check adjacent nodes:
        │ │ Check       │ │
        │ │ adjacent    │ │    IF original_requester in my_adjacent_nodes:
        │ │ nodes       │ │      → Respond directly
        │ │             │ │
        │ │ IF requester│ │    ELSE:
        │ │ adjacent:   │ │      → Broadcast with response request
        │ │ → respond   │ │         (carry original requester info)
        │ │             │ │
        │ │ ELSE:       │ │  ELSE (should_respond == False):
        │ │ → broadcast │ │    → Normal broadcast
        │ │ with        │ │
        │ │ response    │ │
        │ │ request     │ │
        │ └─────────────┘ │
        └─────────────────┘
        """
        if not task.should_respond:
            # Normal broadcast
            self._execute_normal_broadcast(task, agent_result)
        else:
            # Check if original requester is adjacent
            adjacent_nodes_uids = self._get_adjacent_nodes_uids()
            if task.response_to and task.response_to in adjacent_nodes_uids:
                # Direct response
                self._execute_direct_response(task, agent_result, original_packet)
            else:
                # Broadcast with response request
                self._execute_broadcast_with_response(task, agent_result)

    def _get_adjacent_nodes_uids(self) -> set[str]:
        """Get adjacent node UIDs from network topology."""
        adjacent_nodes = self.get_adjacent_nodes()
        return set(adjacent_nodes.keys())

    def _execute_direct_response(
        self, task: Task, agent_result: AgentResult, original_packet
    ) -> None:
        """Send direct response to requester - finished work."""
        response_task = Task.respond_success(
            original_task=task, result=agent_result, processed_by=self.uid
        )
        self.reply_task(original_packet, response_task)

    def _execute_broadcast_with_response(self, task: Task, agent_result: AgentResult) -> None:
        """Broadcast with response request - finished work."""
        response_task = task.fork(
            content="finished work", processed_by=self.uid, result=agent_result
        )
        response_task.should_respond = True
        response_task.response_to = task.response_to
        response_task.correlation_task_id = task.task_id  # Set correlation for response tracking

        self.broadcast_task(response_task)

    def _execute_normal_broadcast(self, task: Task, agent_result: AgentResult) -> None:
        """Normal broadcast - continue work."""
        forked_task = task.fork(content="continue work", processed_by=self.uid, result=agent_result)
        self.broadcast_task(forked_task)

    def _create_agent_result(self, execution_result: dict[str, Any]) -> AgentResult:
        """
        Create AgentResult from execution result dict.

        Args:
            execution_result: Result dict from _process_with_llm with keys:
                - output: The content/response
                - success: Whether execution succeeded
                - error: Error message if failed
                - reasoning: Agent's reasoning process
                - metadata: Execution metadata
                - metrics: Performance metrics
        """
        # Extract output/content
        output = execution_result.get("output", "")
        if output is None:
            output = ""

        # If execution failed but no output, use error as content
        content = str(output) if output else execution_result.get("error", "No output produced")

        return AgentResult(
            content=content,
            agent_id=self.uid,
            agent_name=self.display_name,
            success=execution_result.get("success", True),
            error=execution_result.get("error"),
            reasoning=execution_result.get("reasoning", ""),
            execution_metadata=execution_result.get("metadata", {}),
            metrics=execution_result.get("metrics", {}),
        )

    def _add_agent_result_to_workspace(self, thread_id: str, agent_result: AgentResult) -> None:
        """Add agent result to workspace using new service architecture."""
        self.workspaces.add_result(thread_id, agent_result)

    def get_thread_hierarchy_info(self, thread_id: str) -> str:
        """
        Example method showing clean usage of thread service.

        Demonstrates how to access thread hierarchy information
        using the new SOLID architecture.
        """
        if not thread_id:
            return "No thread ID provided"

        # Get thread hierarchy information
        thread = self.threads.get_thread(thread_id)
        if not thread:
            return f"Thread {thread_id} not found"

        # Get hierarchy path
        hierarchy_path = self.threads.get_hierarchy_path(thread_id)
        depth = self.threads.get_thread_depth(thread_id)
        root_thread = self.threads.find_root_thread(thread_id)

        info = [
            f"Thread: {thread.title} ({thread_id})",
            f"Initiator: {thread.initiator}",
            f"Hierarchy Depth: {depth}",
            f"Root Thread: {root_thread}",
            f"Hierarchy Path: {' → '.join(hierarchy_path)}",
        ]

        return "\n".join(info)

    def get_workspace_summary(self, thread_id: str) -> str:
        """
        Example method showing clean usage of workspace service.

        Demonstrates comprehensive workspace content access
        using the new SOLID architecture.
        """
        if not thread_id:
            return "No thread ID provided"

        # Get workspace content using focused services
        summary = self.workspaces.get_workspace_summary(thread_id)
        facts = self.workspaces.get_facts(thread_id)
        results = self.workspaces.get_results(thread_id)
        tasks = self.workspaces.get_tasks(thread_id)
        recent_messages = self.workspaces.get_recent_messages(thread_id, 5)

        info = [
            f"Workspace Summary for Thread: {thread_id}",
            f"Facts: {len(facts)} items",
            f"Results: {len(results)} items",
            f"Tasks: {len(tasks)} items",
            f"Recent Messages: {len(recent_messages)} items",
            f"Last Updated: {summary.get('last_updated', 'Unknown')}",
        ]

        # Add recent facts if any
        if facts:
            info.append("\nRecent Facts:")
            for fact in facts[-3:]:  # Last 3 facts
                info.append(f"  - {fact}")

        return "\n".join(info)
