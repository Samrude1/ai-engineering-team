import ast
import os
import sys
import tempfile
import unittest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from engineering_team.utils import (
    GRADIO_VERSION_PIN,
    clean_python_code,
    clean_requirements_content,
    guardrail_backend_code,
    guardrail_frontend_code,
    guardrail_readme_output,
    guardrail_requirements_output,
    guardrail_test_code,
    is_valid_requirement_line,
    save_task_artifact,
    unwrap_markdown_document,
    validate_generated_project,
)


class _DummyTaskOutput:
    def __init__(self, raw: str):
        self.raw = raw
        self.pydantic = None


class TestGenerationPipelineFixes(unittest.TestCase):
    """Regression suite covering all findings from GENEROINNIN_VIKARAPORTTI.md."""

    def test_requirements_strips_fences_stdlib_and_pins_gradio(self):
        # Exact broken shape reported in section 1.1
        raw_llm_reqs = "```\ngradio\n```\nmath\nos\nlogic\nrequests\n"
        cleaned = clean_requirements_content(raw_llm_reqs, local_module_names={"logic.py"})
        lines = [l.strip() for l in cleaned.splitlines() if l.strip()]

        self.assertIn(GRADIO_VERSION_PIN, lines)
        self.assertIn("requests", lines)
        self.assertNotIn("```", lines)
        self.assertNotIn("math", lines)
        self.assertNotIn("os", lines)
        self.assertNotIn("logic", lines)
        self.assertTrue(all(is_valid_requirement_line(l) for l in lines))

    def test_requirements_does_not_force_unused_requests(self):
        cleaned = clean_requirements_content("```text\ngradio\n```")
        lines = [l.strip() for l in cleaned.splitlines() if l.strip()]
        self.assertEqual(lines, [GRADIO_VERSION_PIN])

    def test_readme_outer_markdown_fence_unwrapped_preserving_inner_blocks(self):
        # Exact issue from section 1.1 & 3.4
        wrapped_readme = (
            "```markdown\n"
            "# Simple Calculator\n\n"
            "## Setup\n"
            "```bash\n"
            "git clone <repository-url>\n"
            "pip install -r requirements.txt\n"
            "python app.py\n"
            "```\n"
            "```"
        )
        ok, cleaned = guardrail_readme_output(_DummyTaskOutput(wrapped_readme))
        self.assertTrue(ok)
        self.assertTrue(cleaned.startswith("# Simple Calculator"))
        self.assertFalse(cleaned.strip().endswith("```\n```"))
        self.assertIn("```bash\npip install -r requirements.txt\npython app.py\n```", cleaned)
        self.assertNotIn("<repository-url>", cleaned)

    def test_python_cleaner_preserves_inner_docstring_fences(self):
        wrapped_py = (
            "Here is the implementation:\n"
            "```python\n"
            "class Calculator:\n"
            '    """Example:\n'
            "    ```python\n"
            "    c = Calculator()\n"
            "    ```\n"
            '    """\n'
            "    def add(self, a: float, b: float) -> float:\n"
            "        if isinstance(a, bool) or isinstance(b, bool):\n"
            "            raise TypeError('Booleans are not numbers')\n"
            "        return a + b\n"
            "```\n"
        )
        cleaned = clean_python_code(wrapped_py)
        tree = ast.parse(cleaned)
        classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        self.assertEqual(classes, ["Calculator"])
        self.assertIn("def add", cleaned)

    def test_truncated_unit_test_file_rejected_by_guardrail(self):
        # Exact truncation shape reported in section 1.2
        truncated_tests = (
            "import unittest\n"
            "from logic import System\n\n"
            "class TestSystem(unittest.TestCase):\n"
            "    def test_statistics_counts_errors(self):\n"
            '        self.system = System()\n'
            '        self.system.calculate("add", 1, 1)\n'
            '        self.system.calculate("subtract", 5,\n'
        )
        ok, error_msg = guardrail_test_code(_DummyTaskOutput(truncated_tests))
        self.assertFalse(ok)
        self.assertIn("SyntaxError", error_msg)

    def test_valid_unit_test_file_appends_unittest_main(self):
        valid_tests = (
            "import unittest\n\n"
            "class TestMath(unittest.TestCase):\n"
            "    def test_addition(self):\n"
            "        self.assertEqual(1 + 1, 2)\n"
        )
        ok, cleaned = guardrail_test_code(_DummyTaskOutput(valid_tests))
        self.assertTrue(ok)
        self.assertIn("unittest.main()", cleaned)
        ast.parse(cleaned)

    def test_frontend_zero_host_and_readonly_rewritten_for_windows(self):
        # Exact issues from section 2.2 & Gradio API compatibility
        raw_app = (
            "```python\n"
            "import gradio as gr\n"
            "from logic import System\n\n"
            "with gr.Blocks(title='Calc') as app:\n"
            "    state = gr.State(lambda: System())\n"
            "    out = gr.Textbox(label='Result', readonly=True)\n\n"
            "if __name__ == '__main__':\n"
            "    app.launch(server_name='0.0.0.0', server_port=7860)\n"
            "```"
        )
        ok, cleaned = guardrail_frontend_code(_DummyTaskOutput(raw_app))
        self.assertTrue(ok)
        self.assertNotIn("0.0.0.0", cleaned)
        self.assertNotIn("readonly=True", cleaned)
        self.assertIn("interactive=False", cleaned)
        self.assertIn('os.getenv("GRADIO_SERVER_NAME", "127.0.0.1")', cleaned)
        self.assertIn("import os", cleaned)
        ast.parse(cleaned)

    def test_save_task_artifact_sanitizes_all_file_types_and_validates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_task_artifact(
                _DummyTaskOutput("```markdown\n# Design Blueprint\n\nClean architecture.\n```"),
                "design_task",
                os.path.join(tmpdir, "logic.py_design.md"),
            )
            save_task_artifact(
                _DummyTaskOutput(
                    "```python\nclass System:\n    def ping(self) -> str:\n        return 'ok'\n```"
                ),
                "code_task",
                os.path.join(tmpdir, "logic.py"),
            )
            save_task_artifact(
                _DummyTaskOutput(
                    "```python\nimport gradio as gr\nfrom logic import System\n"
                    "with gr.Blocks() as demo:\n    s = gr.State(lambda: System())\n"
                    "demo.launch(server_name='0.0.0.0')\n```"
                ),
                "frontend_task",
                os.path.join(tmpdir, "app.py"),
            )
            save_task_artifact(
                _DummyTaskOutput(
                    "```python\nimport unittest\nfrom logic import System\n"
                    "class TestSystem(unittest.TestCase):\n"
                    "    def test_ping(self):\n        self.assertEqual(System().ping(), 'ok')\n```"
                ),
                "test_task",
                os.path.join(tmpdir, "test_logic.py"),
            )
            save_task_artifact(
                _DummyTaskOutput("```markdown\n# Project README\n\nRun `python app.py`.\n```"),
                "documentation_task",
                os.path.join(tmpdir, "README.md"),
            )
            save_task_artifact(
                _DummyTaskOutput("```\ngradio\n```"),
                "requirements_task",
                os.path.join(tmpdir, "requirements.txt"),
            )

            report = validate_generated_project(
                tmpdir,
                "logic.py",
                class_name="System",
                run_unit_tests=True,
            )
            self.assertTrue(report["valid"], msg=f"Unexpected validation errors: {report['errors']}")

    def test_sample_showcase_passes_full_validation_and_unit_tests(self):
        showcase_dir = os.path.join(ROOT_DIR, "sample_showcase")
        report = validate_generated_project(
            showcase_dir,
            "accounts.py",
            class_name="Account",
            run_unit_tests=True,
        )
        self.assertTrue(report["valid"], msg=f"Showcase validation errors: {report['errors']}")


if __name__ == "__main__":
    unittest.main()
