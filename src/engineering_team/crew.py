import os
from crewai import Agent, Crew, LLM, Process, Task
from crewai.project import CrewBase, agent, crew, task
from pydantic import BaseModel, Field

from engineering_team.utils import (
    guardrail_backend_code,
    guardrail_design_output,
    guardrail_frontend_code,
    guardrail_readme_output,
    guardrail_requirements_output,
    guardrail_test_code,
)


class CodeOutput(BaseModel):
    code: str = Field(description="The full Python source code.")
    description: str = Field(description="A brief description of what the code does.")


def _resolve_max_tokens(model_name: str, default_limit: int = 8192) -> int:
    """
    Returns a safe output token ceiling for the chosen model so large code/test files
    do not truncate mid-statement while respecting legacy 4096-token model caps.
    """
    configured = int(os.getenv("MAX_LLM_TOKENS", str(default_limit)))
    lower_name = (model_name or "").lower()
    if "claude-3-haiku" in lower_name and "3.5" not in lower_name:
        return min(configured, 4096)
    return configured


@CrewBase
class EngineeringTeam():
    """EngineeringTeam crew"""

    agents_config = 'config/agents.yaml'
    tasks_config = 'config/tasks.yaml'

    def __init__(self, task_callback=None, step_callback=None, lead_model=None, engineer_model=None):
        self.task_callback = task_callback
        self.step_callback = step_callback

        resolved_lead = lead_model or os.getenv("LEAD_MODEL", "openrouter/anthropic/claude-opus-4.5")
        resolved_engineer = engineer_model or os.getenv("ENGINEER_MODEL", "openrouter/anthropic/claude-sonnet-4.5")
        resolved_writer = os.getenv("WRITER_MODEL", "openrouter/openai/gpt-4o")

        self.lead_llm = LLM(
            model=resolved_lead,
            max_tokens=_resolve_max_tokens(resolved_lead),
        )
        self.engineer_llm = LLM(
            model=resolved_engineer,
            max_tokens=_resolve_max_tokens(resolved_engineer),
        )
        self.writer_llm = LLM(
            model=resolved_writer,
            max_tokens=_resolve_max_tokens(resolved_writer),
        )

    @agent
    def engineering_lead(self) -> Agent:
        return Agent(
            config=self.agents_config['engineering_lead'],
            llm=self.lead_llm,
            verbose=True,
            allow_code_execution=False,
        )

    @agent
    def backend_engineer(self) -> Agent:
        return Agent(
            config=self.agents_config['backend_engineer'],
            llm=self.engineer_llm,
            verbose=True,
            allow_code_execution=False,
            max_execution_time=500,
            max_retry_limit=3,
        )

    @agent
    def frontend_engineer(self) -> Agent:
        return Agent(
            config=self.agents_config['frontend_engineer'],
            llm=self.engineer_llm,
            verbose=True,
            allow_code_execution=False,
            max_execution_time=500,
            max_retry_limit=3,
        )

    @agent
    def test_engineer(self) -> Agent:
        return Agent(
            config=self.agents_config['test_engineer'],
            llm=self.engineer_llm,
            verbose=True,
            allow_code_execution=False,
            max_execution_time=500,
            max_retry_limit=3,
        )

    @agent
    def documentation_engineer(self) -> Agent:
        return Agent(
            config=self.agents_config['documentation_engineer'],
            llm=self.writer_llm,
            verbose=True,
            allow_code_execution=False,
        )

    @task
    def design_task(self) -> Task:
        return Task(
            name="design_task",
            config=self.tasks_config['design_task'],
            guardrail=guardrail_design_output,
            guardrail_max_retries=2,
        )

    @task
    def code_task(self) -> Task:
        return Task(
            name="code_task",
            config=self.tasks_config['code_task'],
            guardrail=guardrail_backend_code,
            guardrail_max_retries=2,
        )

    @task
    def frontend_task(self) -> Task:
        return Task(
            name="frontend_task",
            config=self.tasks_config['frontend_task'],
            guardrail=guardrail_frontend_code,
            guardrail_max_retries=2,
        )

    @task
    def test_task(self) -> Task:
        return Task(
            name="test_task",
            config=self.tasks_config['test_task'],
            guardrail=guardrail_test_code,
            guardrail_max_retries=2,
        )

    @task
    def documentation_task(self) -> Task:
        return Task(
            name="documentation_task",
            config=self.tasks_config['documentation_task'],
            guardrail=guardrail_readme_output,
            guardrail_max_retries=2,
        )

    @task
    def requirements_task(self) -> Task:
        return Task(
            name="requirements_task",
            config=self.tasks_config['requirements_task'],
            guardrail=guardrail_requirements_output,
            guardrail_max_retries=2,
        )

    @crew
    def crew(self) -> Crew:
        """Creates the engineering crew"""
        return Crew(
            agents=self.agents,
            tasks=self.tasks,
            process=Process.sequential,
            verbose=True,
            task_callback=self.task_callback,
            step_callback=self.step_callback,
        )
