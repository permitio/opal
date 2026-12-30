import base64
import json
import os
import secrets
import shutil
import subprocess
import threading
from collections.abc import Generator, Iterable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import cast, override

import pytest
from git import Actor, Repo
from git.objects import Commit, Tree
from gitdb import IStream
from opal_common.git_utils.commit_viewer import (
    CommitViewer,
    VersionedDirectory,
    VersionedFile,
    VersionedNode,
)

REGO_CONTENTS = """
# Role-based Access Control (RBAC)
# --------------------------------
package {package_name}

# By default, deny requests.
default allow = false
"""


class Helpers:
    @staticmethod
    def rego_contents(package_name: str = "app.rbac") -> str:
        return REGO_CONTENTS.format(package_name=package_name)

    @staticmethod
    def json_contents() -> str:
        return json.dumps({"roles": ["admin"]})

    @staticmethod
    def create_new_file_commit(
        repo: Repo,
        filename: str | Path,
        contents: str = "bla bla\n",
        commit_msg: str = "add file",
    ) -> None:
        filename = str(filename)
        Path(filename).write_text(contents)
        author = Actor("John doe", "john@doe.com")
        repo.index.add([filename])
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def create_modify_file_commit(
        repo: Repo,
        filename: str | Path,
        contents: str = "more\ncontent\n",
        commit_msg: str = "change file",
    ) -> None:
        filename = str(filename)
        with Path(filename).open("a") as file:
            file.write(contents)
        author = Actor("John doe", "john@doe.com")
        repo.index.add([filename])
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def create_delete_file_commit(
        repo: Repo, filename: str | Path, commit_msg: str = "delete file"
    ) -> None:
        filename = str(filename)
        author = Actor("John doe", "john@doe.com")
        repo.index.remove([filename], working_tree=True)
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def create_rename_file_commit(
        repo: Repo,
        filename: str | Path,
        new_filename: str | Path,
        commit_msg: str = "rename file",
    ) -> None:
        filename = str(filename)
        new_filename = str(new_filename)
        author = Actor("John doe", "john@doe.com")
        repo.index.move([filename, new_filename])
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def commit_through_index(
        repo: Repo, files: dict[bytes, bytes], deleted: Iterable[bytes] = ()
    ) -> Commit:
        """A commit on the last one with ``files`` (path: contents) and without ``deleted``.

        Through the index alone: not every file system can hold a name that is not UTF-8.
        """
        for name, contents in files.items():
            blob = repo.odb.store(IStream("blob", len(contents), BytesIO(contents)))
            entry = f"100644,{blob.hexsha.decode()},{os.fsdecode(name)}"
            repo.git.update_index("--add", "--cacheinfo", entry)
        for name in deleted:
            repo.git.update_index("--force-remove", os.fsdecode(name))
        author = Actor("John doe", "john@doe.com")
        commit = Commit.create_from_tree(
            repo, repo.git.write_tree(), "change", head=True, author=author, committer=author
        )
        # Read again: the tree of a commit that was just made has no path to walk it by.
        return repo.commit(commit.hexsha)

    @staticmethod
    def files_holding(git_dir: Path, secret: str) -> list[str]:
        """The files under ``git_dir`` whose bytes hold ``secret``, relative to it."""
        return sorted(
            str(path.relative_to(git_dir))
            for path in Path(git_dir).rglob("*")
            if path.is_file() and secret.encode() in path.read_bytes()
        )


class WalkPerLookupViewer(CommitViewer):
    """CommitViewer with the lookups of 0.10.0.

    Every lookup walks the commit's tree from its root until it meets the
    node it asks for. The reference the tests hold CommitViewer's lookups to.
    """

    @override
    def get_node(self, path: Path) -> VersionedNode | None:
        return next(self.nodes(lambda n: n.path == path), None)

    @override
    def get_directory(self, path: Path) -> VersionedDirectory | None:
        return next(self.directories(lambda n: n.path == path), None)

    @override
    def get_file(self, path: Path) -> VersionedFile | None:
        return next(self.files(lambda n: n.path == path), None)

    @override
    def exists(self, path: Path) -> bool:
        return path in self.paths


@pytest.fixture
def root_walks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The walks of a commit's whole tree that start while the test runs.

    One entry per walk: the sha of the commit whose tree a viewer started
    to walk.
    """
    walk = CommitViewer._nodes_in_tree
    walks: list[str] = []

    def _walk(viewer: CommitViewer, root: Tree) -> Generator[VersionedNode]:
        if root.path == "":  # a commit's own tree; its subtrees have their paths
            walks.append(viewer._commit.hexsha)
        yield from walk(viewer, root)

    monkeypatch.setattr(CommitViewer, "_nodes_in_tree", _walk)
    return walks


@pytest.fixture
def helpers() -> Helpers:
    return Helpers()


@pytest.fixture
def local_repo(tmp_path: Path, helpers: Helpers) -> Repo:
    """Creates a dummy repo with the following file structure.

    # .
    # ├── other
    # │   ├── abac.rego
    # │   └── data.json
    # │   └── some.json
    # ├── rbac.rego
    # ├── ignored.json
    # ├── mylist.txt
    # └── some
    #     └── dir
    #         └── to
    #             └── file.rego
    """
    root: Path = tmp_path / "myrepo"
    root.mkdir()
    repo = Repo.init(root, initial_branch="master")

    # create file to delete later
    helpers.create_new_file_commit(repo, root / "deleted.rego")

    # creating a text file we can modify later
    helpers.create_new_file_commit(repo, root / "mylist.txt")

    # create rego module file at root dir
    helpers.create_new_file_commit(repo, root / "rbac.rego", contents=helpers.rego_contents())
    helpers.create_new_file_commit(repo, root / "ignored.json", contents=helpers.json_contents())

    # create another rego and data module files at subdirectory
    other = root / "other"
    other.mkdir()
    helpers.create_new_file_commit(
        repo, other / "abac.rego", contents=helpers.rego_contents("app.abac")
    )
    helpers.create_new_file_commit(repo, other / "data.json", contents=helpers.json_contents())
    # this json is not an opa data module
    helpers.create_new_file_commit(repo, other / "some.json", contents=helpers.json_contents())

    # create another rego at another subdirectory
    somedir = root / "some/dir/to"
    somedir.mkdir(parents=True)
    helpers.create_new_file_commit(
        repo, somedir / "file.rego", contents=helpers.rego_contents("envoy.http.public")
    )

    # create a "modify" commit
    helpers.create_modify_file_commit(repo, root / "mylist.txt")

    # create a "delete" commit
    helpers.create_delete_file_commit(repo, root / "deleted.rego")
    return repo


@pytest.fixture
def local_repo_clone(local_repo: Repo) -> Repo:
    clone_root = Path(local_repo.working_dir).parent / "myclone"
    return local_repo.clone(clone_root)


@pytest.fixture
def repo_with_diffs(local_repo: Repo, helpers: Helpers) -> tuple[Repo, Commit, Commit]:
    repo: Repo = local_repo
    root = Path(repo.working_dir)

    # save initial state as old commit
    previous_head = cast(Commit, repo.head.commit)

    # create "added", "modify", "delete" and "rename" changes
    helpers.create_new_file_commit(
        repo, root / "other/gbac.rego", contents=helpers.rego_contents("app.gbac")
    )
    helpers.create_modify_file_commit(repo, root / "mylist.txt")
    helpers.create_delete_file_commit(repo, root / "other/data.json")
    helpers.create_rename_file_commit(repo, root / "ignored.json", root / "ignored2.json")

    # save the new head as the new commit
    new_head = cast(Commit, repo.head.commit)

    return (repo, previous_head, new_head)


class BasicAuthGitServer(ThreadingHTTPServer):
    """``git http-backend`` over HTTP on 127.0.0.1, serving the repositories under ``root``.

    It serves a request with the basic credentials of ``user`` and
    ``password`` only (as they are when the request comes: a test can change
    them): any other request is answered 401. The headers of every request
    are kept in ``requests``.
    """

    daemon_threads = True

    def __init__(self, root: Path, user: str, password: str) -> None:
        super().__init__(("127.0.0.1", 0), _GitHttpHandler)
        self.root = root
        self.user = user
        self.password = password
        self.requests: list[dict[str, str]] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def authorization(self) -> str:
        """The Authorization header of a request the server answers."""
        encoded = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        return f"Basic {encoded}"

    @property
    def userinfo(self) -> str:
        """The user and password as a URL gives them.

        That is the user alone when the password is empty.
        """
        return f"{self.user}:{self.password}" if self.password else self.user

    @property
    def secret(self) -> str:
        """The password, or the user when the password is empty."""
        return self.password or self.user

    def url(self, name: str, userinfo: str = "") -> str:
        prefix = f"{userinfo}@" if userinfo else ""
        return f"http://{prefix}127.0.0.1:{self.server_address[1]}/{name}"


class _GitHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def _serve(self) -> None:
        server = self.server
        assert isinstance(server, BasicAuthGitServer)
        server.requests.append(dict(self.headers))
        if self.headers.get("Authorization") != server.authorization:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path, _, query = self.path.partition("?")
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        env = {
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_PROJECT_ROOT": str(server.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": "127.0.0.1",
        }
        if self.headers.get("Git-Protocol", ""):
            env["GIT_PROTOCOL"] = self.headers["Git-Protocol"]
        if self.headers.get("Content-Encoding", ""):
            env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
        git = shutil.which("git")
        assert git is not None, "this test needs git on PATH"
        out = subprocess.run(
            [git, "http-backend"], input=body, env=env, capture_output=True, check=False
        ).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head.decode("latin-1").split("\r\n"):
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            elif key:
                headers.append((key, value.strip()))
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def basic_auth_git_server(
    request: pytest.FixtureRequest, local_repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> Iterator[BasicAuthGitServer]:
    """A BasicAuthGitServer of ``local_repo`` (at ``url("myrepo")``).

    Its user is ``alice`` and its password is made as the test runs; with the
    param ``user-alone``, its user is made as the test runs (a token in the
    user's place) and its password is empty.

    git reads no config file of the machine's or the user's while the test
    runs, so that a credential helper they name (a keychain, say) is given
    none of the test's credentials, whatever the code under test does.
    """
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = Path(local_repo.working_dir).parent
    made = secrets.token_urlsafe(16)
    if getattr(request, "param", "user-password") == "user-alone":
        server = BasicAuthGitServer(root, made, "")
    else:
        server = BasicAuthGitServer(root, "alice", made)
    yield server
    server.shutdown()
    server.server_close()
