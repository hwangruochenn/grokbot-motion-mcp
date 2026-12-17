"""Optional Codex SDK subprocess used by an explicitly configured live adapter."""

import os
import sys


def main():
    from openai_codex import Codex, CodexConfig, Sandbox

    config = CodexConfig(
        cwd=os.getcwd(),
        config_overrides=(
            'forced_login_method="chatgpt"',
            'approval_policy="never"',
            'web_search="disabled"',
            "mcp_servers={}",
            "features.shell_tool=false",
        ),
    )
    with Codex(config) as client:
        thread = client.thread_start(cwd=os.getcwd(), sandbox=Sandbox.read_only)
        answer = thread.run(sys.stdin.buffer.read().decode("utf8"))
        sys.stdout.buffer.write(answer.final_response.encode("utf8"))


if __name__ == "__main__":
    main()
