# Copyright (C) 2022 - 2026 ANSYS, Inc. and/or its affiliates.
# SPDX-License-Identifier: MIT
#
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import io
import logging
import os
import tarfile
from unittest import mock

import ansys
from ansys.pyensight.core import DockerLauncher, enshell_grpc
from ansys.pyensight.core.common import get_host_port
from ansys.pyensight.core.dockerlauncher import (
    _iter_tar_members_from_stream,
    find_ansys_version_dir,
)
import docker
import pytest


def test_stream_reader_close():
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w"):
        pass

    tf, reader = _iter_tar_members_from_stream(iter([archive.getvalue()]))
    tf.close()
    reader.close()
    assert reader.closed
    reader.close()


@pytest.mark.parametrize(
    ("member_name", "expected"),
    [("ansys_inc/v251/CEI/BUILDINFO.txt", "v251"), ("other", "")],
)
def test_find_ansys_version_dir_closes_reader(mocker, member_name, expected):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tf:
        member = tarfile.TarInfo(member_name)
        member.size = 32768
        tf.addfile(member, io.BytesIO(b"x" * member.size))

    data = archive.getvalue()
    chunks = [data[i : i + 10240] for i in range(0, len(data), 10240)]
    stream = iter(chunks)
    container = mock.Mock()
    container.get_archive.return_value = (stream, {})
    reader_spy = mocker.spy(ansys.pyensight.core.dockerlauncher, "_iter_tar_members_from_stream")

    assert find_ansys_version_dir(container) == expected
    assert reader_spy.spy_return[1].closed
    if expected:
        assert next(stream, None) is not None


def test_start(mocker, capsys, caplog, enshell_mock, tmpdir):
    mocked_session = mock.MagicMock("MockedSession")
    mocked_session._build_liben_vnc_ws = mock.MagicMock("mocked_liben_vnc_ws")
    mocker.patch.object(ansys.pyensight.core.session, "Session", return_value=mocked_session)
    values_run_command = enshell_mock[1].copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    os.environ["ANSYSLMD_LICENSE_FILE"] = "1055@mockedserver.com"
    docker_client = mock.MagicMock("Docker")
    run = mock.MagicMock("MockedRun")
    run.images = mock.MagicMock("DockerImages")
    run.images.pull = lambda x: ""
    docker_client.containers = mock.MagicMock("MockedContainers")
    docker_client.containers.run = mock.MagicMock("MockedContainer")
    mocker.patch.object(docker_client.containers, "run", return_value=run)
    mocker.patch.object(docker, "from_env", return_value=docker_client)
    os.environ["PYENSIGHT_DEBUG"] = "1"
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(
        data_directory=".",
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        use_sos=2,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    launcher.start()
    assert launcher._liben_rest
    assert launcher._enable_rest_api
    launcher = DockerLauncher(
        data_directory=".",
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        use_sos=2,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 245))
    launcher.start()
    assert not launcher._enable_rest_api
    assert not launcher._liben_rest
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(
        data_directory=".",
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    with caplog.at_level(logging.DEBUG):
        assert launcher.start() == mocked_session
        out, err = capsys.readouterr()
        assert "Ansys Version= 345" in out
        assert (
            "Running container super_ensight with cmd -app -v 3 -grpc_server"
            in caplog.records[1].message
        )
        assert "Starting EnSight with args: -batch -v 3 -grpc_server" in caplog.records[11].message
    assert launcher.ansys_version() == "345"
    # No data volume
    mocker.patch.object(DockerLauncher, "_is_system_egl_capable", return_value=True)
    os.environ["PYENSIGHT_FORCE_ENSIGHT_EGL"] = "1"
    os.environ["ENSIGHT_ANSYS_LAUNCH"] = "1"
    os.environ["ENSIGHT_ANSYS_APIP_CONFIG"] = "1"
    # Data volume + egl
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(
        data_directory=".",
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        use_egl=True,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    launcher.start()
    # No Data Volume + egl
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        use_egl=True,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    launcher.start()
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(use_dev=True, docker_image_name="super_ensight", timeout=5)
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    launcher.start()
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(
        data_directory=".",
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    launcher.start()
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])
    launcher = DockerLauncher(
        data_directory=".",
        use_dev=True,
        docker_image_name="super_ensight",
        timeout=5,
        use_sos=3,
        grpc_disable_tls=True,
        grpc_use_tcp_sockets=True,
    )
    mocker.patch.object(launcher, "_grpc_version_check", return_value=(True, 345))
    launcher.start()
    values_run_command[0] = [1, "cannot set no reroute"]
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    with pytest.raises(RuntimeError) as exec_info:
        launcher.start()
    assert (
        "Error sending EnShell command: set_no_reroute_log ret: [1, 'cannot set no reroute']"
        in str(exec_info)
    )
    values_run_command[0] = [0, "set_no_reroute_log"]
    enshell_mock[0].run_command.side_effect = values_run_command.copy()
    mocker.patch.object(enshell_grpc, "EnShellGRPC", return_value=enshell_mock[0])


def test_pull(mocker):
    def simulate_network_issue(image):
        raise ConnectionAbortedError

    docker_client = mock.MagicMock("Docker")
    docker_client.images = mock.MagicMock("ImagesInterface")
    docker_client.images.pull = mock.MagicMock("Pull")
    docker_client.images.pull = lambda unused: True
    mocker.patch.object(docker, "from_env", return_value=docker_client)
    launcher = DockerLauncher(data_directory=".", grpc_disable_tls=True, grpc_use_tcp_sockets=True)
    launcher.pull()
    docker_client.images.pull = simulate_network_issue
    with pytest.raises(RuntimeError) as exec_info:
        launcher.pull()
    assert "pull Docker image: ghcr.io/ansys-internal/ensight" in str(exec_info)
    assert get_host_port("http://ensight.com:3000") == ("ensight.com", 3000)
