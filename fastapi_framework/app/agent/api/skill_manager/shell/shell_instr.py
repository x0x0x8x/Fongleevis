from typing import Type
import platform
from .common import BaseSkill, SkillResult
#from app.agent.api.skill_manager.common import BaseSkill, SkillResult

if platform.system() == "Windows":
    from .myshell import PtyShell
else:
    from .myshell_linux import PtyShell

class ShellSkill(BaseSkill):
    name = "shell"
    if platform.system() == "Windows":
        description = """
    Windows CMD terminal.

    Only use CMD syntax.
    Do not use Linux commands.
    Paths should use forward slash (/).
    """

        command_description = """
    Command to execute in CMD.

    Examples:
    - dir C:/workspace
    - cd /d C:/workspace/project
    
    禁用findstr命令!
    """
    else:
        description = """
    Linux shell terminal.

    Only use Linux shell syntax.
    Do not use Windows CMD commands.
    """

        command_description = """
    Command to execute in shell.

    Examples:
    - ls -la /workspace
    - cd /workspace/project
    - grep -n "keyword" /workspace/file.txt
    """

    def __init__(self):
        self.shell = None

    def init(self, **kwargs):
        base_command = kwargs.get("base_command")
        self.shell = PtyShell(base_cmd=base_command)
        pass

    def execute(self, **kwargs) -> SkillResult:
        if self.shell is None:
            return SkillResult(
                success=False,
                error_message="No shell available",
                data=None,
            )
        command = kwargs.get("command")
        if not command or command.strip() == "":
            return SkillResult(
                success=False,
                error_message="No command provided or command is empty",
                data=None,
            )

        try:
            output, err = self.shell.send(command)
            if err:
                return SkillResult(
                    success=False,
                    error_message=f"Shell Error: {output}",
                    data=None,
                )

            return SkillResult(
                success=True,
                error_message=None,
                data=output,
            )

        except Exception as e:
            print("shell skill error:", e)
            return SkillResult(
                success=False,
                error_message=f"Shell Error: {e}",
                data=None,
            )

    def get_tool_description(self) -> dict:
        """返回 LLM 格式的 function 结构工具说明"""
        return {
            "type": "function",
            "function": {
                "name": ShellSkill.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": self.command_description
                        }
                    },
                    "required": ["command"]
                }
            }
        }

    def get_tool_info(self):
        return self.description

    def drop(self):
        self.shell.drop()
        pass


if __name__ == "__main__":
    shell = ShellSkill()
    shell.init()
    resp = shell.execute(command="echo hi")
    print(resp)
    pass
