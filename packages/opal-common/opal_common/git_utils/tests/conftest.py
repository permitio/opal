import base64
import json
import os
import secrets
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Iterator, List, Tuple, Union

import pytest
from git import Actor, Repo
from git.objects import Commit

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
        filename: Union[str, Path],
        contents: str = "bla bla\n",
        commit_msg: str = "add file",
    ):
        filename = str(filename)
        open(filename, "w").write(contents)
        author = Actor("John doe", "john@doe.com")
        repo.index.add([filename])
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def create_modify_file_commit(
        repo: Repo,
        filename: Union[str, Path],
        contents: str = "more\ncontent\n",
        commit_msg: str = "change file",
    ):
        filename = str(filename)
        open(filename, "a").write(contents)
        author = Actor("John doe", "john@doe.com")
        repo.index.add([filename])
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def create_delete_file_commit(
        repo: Repo, filename: Union[str, Path], commit_msg: str = "delete file"
    ):
        filename = str(filename)
        author = Actor("John doe", "john@doe.com")
        repo.index.remove([filename], working_tree=True)
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def create_rename_file_commit(
        repo: Repo,
        filename: Union[str, Path],
        new_filename: Union[str, Path],
        commit_msg: str = "rename file",
    ):
        filename = str(filename)
        new_filename = str(new_filename)
        author = Actor("John doe", "john@doe.com")
        repo.index.move([filename, new_filename])
        repo.index.commit(commit_msg, author=author)

    @staticmethod
    def files_holding(git_dir: Path, secret: str) -> List[str]:
        """The files under ``git_dir`` whose bytes hold ``secret``, relative
        to it."""
        return sorted(
            str(path.relative_to(git_dir))
            for path in Path(git_dir).rglob("*")
            if path.is_file() and secret.encode() in path.read_bytes()
        )


@pytest.fixture
def helpers() -> Helpers:
    return Helpers()


@pytest.fixture
def local_repo(tmp_path, helpers: Helpers) -> Repo:
    """creates a dummy repo with the following file structure:

    # .
    # ├── other
    # │   ├── abac.rego
    # │   └── data.json
    # │   └── some.json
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
    helpers.create_new_file_commit(
        repo, root / "rbac.rego", contents=helpers.rego_contents()
    )
    helpers.create_new_file_commit(
        repo, root / "ignored.json", contents=helpers.json_contents()
    )

    # create another rego and data module files at subdirectory
    other = root / "other"
    other.mkdir()
    helpers.create_new_file_commit(
        repo, other / "abac.rego", contents=helpers.rego_contents("app.abac")
    )
    helpers.create_new_file_commit(
        repo, other / "data.json", contents=helpers.json_contents()
    )
    # this json is not an opa data module
    helpers.create_new_file_commit(
        repo, other / "some.json", contents=helpers.json_contents()
    )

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
    clone_root = Path(local_repo.working_tree_dir).parent / "myclone"
    return local_repo.clone(clone_root)


@pytest.fixture
def repo_with_diffs(local_repo: Repo, helpers: Helpers) -> Tuple[Repo, Commit, Commit]:
    repo: Repo = local_repo
    root = Path(repo.working_tree_dir)

    # save initial state as old commit
    previous_head: Commit = repo.head.commit

    # create "added", "modify", "delete" and "rename" changes
    helpers.create_new_file_commit(
        repo, root / "other/gbac.rego", contents=helpers.rego_contents("app.gbac")
    )
    helpers.create_modify_file_commit(repo, root / "mylist.txt")
    helpers.create_delete_file_commit(repo, root / "other/data.json")
    helpers.create_rename_file_commit(
        repo, root / "ignored.json", root / "ignored2.json"
    )

    # save the new head as the new commit
    new_head: Commit = repo.head.commit

    return (repo, previous_head, new_head)


class BasicAuthGitServer(ThreadingHTTPServer):
    """``git http-backend`` over HTTP on 127.0.0.1, serving the repositories
    under ``root``, for a request with the basic credentials of ``user`` and
    ``password`` only (as they are when the request comes: a test can change
    them): any other request is answered 401. The headers of every request
    are kept in ``requests``."""

    daemon_threads = True

    def __init__(self, root: Path, user: str, password: str) -> None:
        super().__init__(("127.0.0.1", 0), _GitHttpHandler)
        self.root = root
        self.user = user
        self.password = password
        self.requests: List[Dict[str, str]] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def authorization(self) -> str:
        """The Authorization header of a request the server answers."""
        encoded = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        return f"Basic {encoded}"

    @property
    def userinfo(self) -> str:
        """The user and password as a URL gives them: the user alone when the
        password is empty."""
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
        if self.headers.get("Git-Protocol"):
            env["GIT_PROTOCOL"] = self.headers["Git-Protocol"]
        if self.headers.get("Content-Encoding"):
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
    request, local_repo: Repo, monkeypatch
) -> Iterator[BasicAuthGitServer]:
    """A BasicAuthGitServer of ``local_repo`` (at ``url("myrepo")``), whose
    user is ``alice`` and whose password is made as the test runs; with the
    param ``user-alone``, whose user is made as the test runs (a token in the
    user's place) and whose password is empty.

    git reads no config file of the machine's or the user's while the test
    runs, so that a credential helper they name (a keychain, say) is given
    none of the test's credentials, whatever the code under test does.
    """
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = Path(local_repo.working_tree_dir).parent
    made = secrets.token_urlsafe(16)
    if getattr(request, "param", "user-password") == "user-alone":
        server = BasicAuthGitServer(root, made, "")
    else:
        server = BasicAuthGitServer(root, "alice", made)
    yield server
    server.shutdown()
    server.server_close()
