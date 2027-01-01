
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from utils.logger import get_logger

logger = get_logger(__name__)


class NSEMCPClient:

    SERVERS = {
        "bhavcopy": "https://mcp.nseindia.in/bhavcopy/cm/mcp"
    }

    def __init__(self):
        self.servers = self.SERVERS

    async def _connect(self, server_name):
        if server_name not in self.servers:
            raise ValueError(
                f"Unknown NSE MCP server: {server_name}"
            )

        url = self.servers[server_name]

        async with streamable_http_client(url) as streams:
            read_stream, write_stream = streams

            async with ClientSession(
                read_stream,
                write_stream,
            ) as session:

                await session.initialize()
                yield session

    async def list_tools(self, server_name):
        if server_name not in self.servers:
            raise ValueError(
                f"Unknown NSE MCP server: {server_name}"
            )

        url = self.servers[server_name]

        async with streamable_http_client(url) as streams:
            read_stream, write_stream = streams

            async with ClientSession(
                read_stream,
                write_stream,
            ) as session:

                await session.initialize()
                result = await session.list_tools()

                return [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.input_schema,
                    }
                    for tool in result.tools
                ]

    async def call_tool(
        self,
        server_name,
        tool_name,
        arguments,
    ):
        if server_name not in self.servers:
            raise ValueError(
                f"Unknown NSE MCP server: {server_name}"
            )

        url = self.servers[server_name]

        logger.info(
            "Connecting to NSE MCP | Server: %s | Tool: %s",
            server_name,
            tool_name,
        )

        try:
            async with streamable_http_client(url) as streams:
                read_stream, write_stream = streams

                async with ClientSession(
                    read_stream,
                    write_stream,
                ) as session:

                    await session.initialize()

                    result = await session.call_tool(
                        tool_name,
                        arguments=arguments,
                    )

                    is_error = getattr(
                        result,
                        "isError",
                        getattr(result, "is_error", False),
                    )

                    content = [
                        {
                            "type": getattr(item, "type", None),
                            "text": getattr(item, "text", None),
                        }
                        for item in getattr(result, "content", [])
                    ]

                    structured_content = getattr(
                        result,
                        "structuredContent",
                        getattr(result, "structured_content", None),
                    )

                    logger.info(
                        "NSE MCP completed | Tool: %s | Error: %s",
                        tool_name,
                        is_error,
                    )

                    return {
                        "isError": is_error,
                        "content": content,
                        "structuredContent": structured_content,
                    }

        except Exception as exc:
            def flatten_exception_group(error):
                if isinstance(error, BaseExceptionGroup):
                    return [
                        leaf
                        for child in error.exceptions
                        for leaf in flatten_exception_group(child)
                    ]
                return [error]

            leaves = flatten_exception_group(exc)
            root_cause = next(
                (
                    leaf
                    for leaf in leaves
                    if leaf.__class__.__name__ not in ("ExceptionGroup",)
                ),
                exc,
            )
            logger.warning(
                "NSE MCP communication failed | Server: %s | Tool: %s "
                "| Root: %s: %s",
                server_name,
                tool_name,
                root_cause.__class__.__name__,
                str(root_cause),
            )
            raise
