import json
import tempfile
import unittest
from pathlib import Path

from scripts.config_contracts import analyze_contracts
from scripts.repository_index import index_repository


class ConfigContractTests(unittest.TestCase):
    def analyze(self, files):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        for relative, source in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(source, bytes):
                path.write_bytes(source)
            else:
                path.write_text(source, encoding="utf-8")
        indexed = index_repository(root)
        result = analyze_contracts(
            indexed, root, repository_id="fixture/repo", revision="fixture-sha"
        )
        temporary.cleanup()
        return result

    def test_environment_reads_trace_to_dotenv_without_exposing_values(self):
        result = self.analyze({
            ".env": "API_KEY=super-secret-value\n",
            "app.py": (
                "import os\n"
                "def read_key():\n"
                "    return os.getenv('API_KEY')\n"
            ),
        })
        reads = result["configuration"]["reads"]
        read = next(item for item in reads if item["source"] == "environment")
        trace = next(item for item in result["configuration"]["traces"] if item["read_id"] == read["id"])
        self.assertEqual(trace["status"], "matched")
        self.assertEqual(len(trace["definition_ids"]), 1)
        self.assertNotIn("super-secret-value", json.dumps(result))
        self.assertFalse(result["coverage"]["config_values_exposed"])

    def test_json_nested_config_reads_trace_and_dynamic_keys_remain_unknown(self):
        result = self.analyze({
            "settings.json": '{\n  "database": {\n    "host": "db.internal",\n    "port": 5432\n  }\n}\n',
            "app.py": (
                "import json\n"
                "settings = json.load(open('settings.json'))\n"
                "def host():\n"
                "    return settings['database']['host']\n"
                "def dynamic(key):\n"
                "    return settings['database'][key]\n"
            ),
        })
        reads = result["configuration"]["reads"]
        host_read = next(item for item in reads if item["source"] == "config_file" and item["key"] == "database.host")
        host_trace = next(item for item in result["configuration"]["traces"] if item["read_id"] == host_read["id"])
        self.assertEqual(host_trace["status"], "matched")
        dynamic = next(item for item in reads if item["dynamic"])
        dynamic_trace = next(item for item in result["configuration"]["traces"] if item["read_id"] == dynamic["id"])
        self.assertEqual(dynamic_trace["status"], "unresolved_dynamic_key")
        self.assertEqual(result["coverage"]["status"], "partial")

    def test_python_literal_nested_configuration_is_indexed(self):
        result = self.analyze({
            "app.py": (
                "CONFIG = {'service': {'timeout': 30}}\n"
                "def timeout():\n"
                "    return CONFIG['service']['timeout']\n"
            )
        })
        definitions = result["configuration"]["definitions"]
        self.assertTrue(any(item["source"] == "python_literal" and item["key"] == "CONFIG.service.timeout" for item in definitions))
        self.assertTrue(any(item["source"] == "python_literal" and item["key"] == "CONFIG.service.timeout" for item in result["configuration"]["reads"]))

    def test_configparser_reads_ini_file_keys(self):
        result = self.analyze({
            "settings.ini": "[app]\ntimeout = 30\n",
            "app.py": (
                "import configparser\n"
                "parser = configparser.ConfigParser()\n"
                "parser.read('settings.ini')\n"
                "def timeout():\n"
                "    return parser.get('app', 'timeout')\n"
            ),
        })
        read = next(item for item in result["configuration"]["reads"] if item["source"] == "configparser")
        trace = next(item for item in result["configuration"]["traces"] if item["read_id"] == read["id"])
        self.assertEqual(read["key"], "app.timeout")
        self.assertEqual(trace["status"], "matched")

    def test_supported_config_inventory_and_yaml_unsupported_status(self):
        result = self.analyze({
            "settings.toml": "[app]\nname = 'demo'\n",
            "settings.json": '{"enabled": true}\n',
            "settings.ini": "[app]\nmode = test\n",
            "settings.yaml": "app:\n  name: demo\n",
            ".env.local": "MODE=dev\n",
            "app.py": "def ok(): return 1\n",
        })
        inventory = {item["path"]: item for item in result["configuration"]["inventory"]}
        self.assertEqual(inventory["settings.toml"]["status"], "parsed")
        self.assertEqual(inventory["settings.json"]["status"], "parsed")
        self.assertEqual(inventory["settings.ini"]["status"], "parsed")
        self.assertEqual(inventory[".env.local"]["status"], "parsed")
        self.assertEqual(inventory["settings.yaml"]["status"], "unsupported_format")
        self.assertEqual(result["coverage"]["status"], "partial")

    def test_annotations_protocols_abstract_classes_dataclasses_and_schemas(self):
        result = self.analyze({
            "contracts.py": (
                "from typing import Protocol, TypedDict\n"
                "from abc import ABC, abstractmethod\n"
                "from dataclasses import dataclass\n"
                "class Reader(Protocol):\n"
                "    def read(self) -> str: ...\n"
                "class BaseReader(ABC):\n"
                "    @abstractmethod\n"
                "    def load(self, name: str) -> str: ...\n"
                "class MemoryReader:\n"
                "    def read(self) -> str: return 'x'\n"
                "class FileReader(BaseReader):\n"
                "    def load(self, name: str) -> str: return name\n"
                "@dataclass\n"
                "class Settings:\n"
                "    host: str\n"
                "class Payload(TypedDict):\n"
                "    name: str\n"
                "class Model(BaseModel):\n"
                "    count: int\n"
            ),
        })
        classes = result["types_and_interfaces"]["classes"]
        kinds = {item["kind"] for item in classes}
        self.assertTrue({"protocol", "abstract_class", "dataclass", "typed_dict", "schema"}.issubset(kinds))
        implementations = result["types_and_interfaces"]["implementation_candidates"]
        self.assertTrue(any(item["relationship"] == "structural_protocol_candidate" for item in implementations))
        self.assertTrue(any(item["relationship"] == "abstract_subclass_candidate" for item in implementations))
        self.assertTrue(any(function["return_annotation"] == "str" for function in result["types_and_interfaces"]["functions"]))

    def test_signature_mismatches_are_candidates_with_both_source_references(self):
        result = self.analyze({
            "app.py": (
                "def send(value: int, required: str) -> str:\n"
                "    return required\n"
                "def caller():\n"
                "    return send(1)\n"
                "def caller_extra():\n"
                "    return send(1, required='ok', extra=True)\n"
            )
        })
        comparisons = result["types_and_interfaces"]["call_contracts"]
        mismatches = [
            candidate for comparison in comparisons
            for candidate in comparison["candidates"]
            if candidate["status"] == "candidate_mismatch"
        ]
        reasons = {reason for candidate in mismatches for reason in candidate["mismatches"]}
        self.assertIn("missing_required_argument:required", reasons)
        self.assertIn("unexpected_keyword:extra", reasons)
        self.assertTrue(all(candidate["certainty"] == "candidate" for candidate in mismatches))
        self.assertTrue(all(candidate["path"] == "app.py" and candidate["line"] > 0 for candidate in mismatches))

    def test_no_application_or_configuration_code_is_executed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "executed.txt"
            (root / "settings.json").write_text('{"secret": "hidden"}', encoding="utf-8")
            (root / "app.py").write_text(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('executed')\n"
                "def read(): return os.getenv('MISSING')\n",
                encoding="utf-8",
            )
            indexed = index_repository(root)
            first = analyze_contracts(indexed, root, repository_id="fixture/repo", revision="sha")
            second = analyze_contracts(indexed, root, repository_id="fixture/repo", revision="sha")
            self.assertEqual(first, second)
            self.assertFalse(marker.exists())

    def test_repository_and_revision_are_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "app.py").write_text("def ok(): return 1\n", encoding="utf-8")
            indexed = index_repository(root)
            with self.assertRaises(ValueError):
                analyze_contracts(indexed, root, repository_id="", revision="sha")


if __name__ == "__main__":
    unittest.main()
