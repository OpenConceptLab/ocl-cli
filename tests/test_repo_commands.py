import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from click.testing import CliRunner

from ocl_cli.api_client import OCLAPIClient
from ocl_cli.main import cli


def make_runner():
    # Click 8.1 mixes stderr into stdout unless told not to; 8.2 dropped mix_stderr and always
    # keeps them apart. Both satisfy click>=8.1.0.
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


class FakeClient:
    def __init__(self):
        self.calls = []

    def create_repo_version(self, *args, **kwargs):
        self.calls.append(("create_repo_version", args, kwargs))
        return {"id": args[2], "version": args[2]}

    def update_repo_version(self, *args, **kwargs):
        self.calls.append(("update_repo_version", args, kwargs))
        return {"id": args[2], "version": args[2]}

    def close(self):
        pass


class FakeConfig:
    def get_server(self, server_id):
        return SimpleNamespace(base_url="https://api.example.test")

    def resolve_token(self, server, token_override=None):
        return token_override


class RepoVersionCommandTest(unittest.TestCase):
    def invoke(self, *args, exit_code=0):
        client = FakeClient()
        with (
            patch("ocl_cli.main.CLIConfig.load", return_value=FakeConfig()),
            patch("ocl_cli.main.OCLAPIClient", return_value=client),
        ):
            result = make_runner().invoke(cli, ["--json", "repo", *args])
        self.assertEqual(result.exit_code, exit_code, result.output)
        return client, result

    def test_version_create_sends_match_algorithms(self):
        client, _ = self.invoke(
            "version-create", "Regenstrief", "LOINC", "2.82", "--match-algorithms", "es, llm"
        )

        [(_, args, kwargs)] = client.calls
        self.assertEqual(args, ("Regenstrief", "LOINC", "2.82"))
        self.assertEqual(kwargs["match_algorithms"], ["es", "llm"])

    def test_version_create_leaves_released_to_the_client_unless_given(self):
        for flags, released in [([], None), (["--released"], True), (["--no-released"], False)]:
            with self.subTest(flags=flags):
                client, _ = self.invoke("version-create", "OCL", "VS", "v1", "--type", "collection", *flags)

                self.assertEqual(client.calls[0][2]["released"], released)

    def test_version_create_without_match_algorithms_lets_the_server_decide(self):
        client, result = self.invoke("version-create", "CIEL", "CIEL", "v2026-10-01")

        [(_, _, kwargs)] = client.calls
        self.assertIsNone(kwargs["match_algorithms"])
        self.assertEqual(result.stderr, "")

    def test_version_update_match_algorithms_warns(self):
        client, result = self.invoke(
            "version-update", "CIEL", "CIEL", "v2026-10-01", "--match-algorithms", "es,llm"
        )

        [(_, _, kwargs)] = client.calls
        self.assertEqual(kwargs["match_algorithms"], ["es", "llm"])
        self.assertIn("Warning", result.stderr)
        self.assertIn("version-create --match-algorithms", result.stderr)
        self.assertEqual(json.loads(result.stdout), {"id": "v2026-10-01", "version": "v2026-10-01"})

    def test_match_algorithms_are_refused_for_collections(self):
        for command in ("version-create", "version-update"):
            client, result = self.invoke(
                command, "CIEL", "Starter", "v1", "--type", "collection", "--match-algorithms", "es,llm",
                exit_code=2,
            )

            self.assertEqual(client.calls, [])
            self.assertIn("--match-algorithms applies to sources only", result.stderr)

    def test_empty_match_algorithms_are_refused(self):
        for command in ("version-create", "version-update"):
            for value in ("", "  ", ",,", " , "):
                client, result = self.invoke(
                    command, "CIEL", "CIEL", "v1", "--match-algorithms", value, exit_code=2
                )

                self.assertEqual(client.calls, [])
                self.assertIn("--match-algorithms needs at least one algorithm", result.stderr)

    def test_version_update_without_match_algorithms_does_not_warn(self):
        _, result = self.invoke("version-update", "CIEL", "CIEL", "v2026-10-01", "--released")

        self.assertEqual(result.stderr, "")


class CreateRepoVersionClientTest(unittest.TestCase):
    def create(self, **kwargs):
        client = OCLAPIClient(base_url="https://api.example.test", token="t")
        with patch.object(OCLAPIClient, "post", return_value={}) as post:
            client.create_repo_version("CIEL", "CIEL", "v1", **kwargs)
        return post.call_args.kwargs["json"]

    def test_body_includes_match_algorithms_when_given(self):
        self.assertEqual(
            self.create(match_algorithms=["es", "llm"]),
            {"id": "v1", "released": True, "match_algorithms": ["es", "llm"]},
        )

    def test_body_leaves_match_algorithms_out_by_default(self):
        self.assertEqual(self.create(), {"id": "v1", "released": True})

    def test_a_collection_version_is_not_released_by_default(self):
        # OCL releases a collection version that builds an expansion only once that's built
        self.assertEqual(self.create(repo_type="collection"), {"id": "v1", "released": False})
        self.assertEqual(self.create(repo_type="collection", released=True), {"id": "v1", "released": True})
        self.assertEqual(self.create(repo_type="source", released=False), {"id": "v1", "released": False})
