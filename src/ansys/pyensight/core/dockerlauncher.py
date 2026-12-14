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

"""Docker Launcher module.

The Docker Launcher module provides PyEnSight with the ability to launch a
:class:`Session<ansys.pyensight.core.Session>` instance using a local Docker
installation or a `PIM <https://github.com/ansys/pypim`_-launched Docker installation.

Examples:
    ::

        from ansys.pyensight.core import DockerLauncher
        launcher = DockerLauncher(data_directory="D:\\data")
        launcher.pull()
        session = launcher.start()
        session.close()

"""

import io
import logging
import os
import re
import subprocess
import tarfile
from threading import Thread
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union
import uuid
import warnings

import requests
import urllib3

try:
    import grpc
except ModuleNotFoundError:  # pragma: no cover
    raise RuntimeError("The grpc module must be installed for DockerLauncher")
except Exception:  # pragma: no cover
    raise RuntimeError("Cannot initialize grpc")

try:
    import docker
except ModuleNotFoundError:  # pragma: no cover
    raise RuntimeError("The docker module must be installed for DockerLauncher")
except Exception:  # pragma: no cover
    raise RuntimeError("Cannot initialize Docker")

from ansys.pyensight.core.common import (
    GRPC_WARNING_MESSAGE,
    find_unused_ports,
    get_file_service,
    grpc_version_check,
    launch_enshell_interface,
    populate_service_host_port,
    pull_image,
)
from ansys.pyensight.core.launcher import Launcher
import ansys.pyensight.core.session
from ansys.pyensight.core.session import Session

if TYPE_CHECKING:
    from docker import DockerClient
    from docker.models.containers import Container


def _iter_tar_members_from_stream(stream_iter):
    """
    Wrap docker-py's stream iterator into a file-like object that tarfile can read
    in streaming mode ('r|*'). This prevents buffering the entire archive.
    """

    class _GenReader(io.RawIOBase):
        def __init__(self, chunks_iter):
            self._iter = iter(chunks_iter)
            self._buf = bytearray()
            self._closed = False

        def readable(self):
            return True

        def readinto(self, b):
            # Fill 'b' with data from internal buffer; fetch from iterator if needed.
            if self._closed:
                return 0
            while len(self._buf) < len(b):
                try:
                    next_chunk = next(self._iter)
                    if not next_chunk:
                        break
                    self._buf.extend(next_chunk)
                except StopIteration:
                    break
            n = min(len(b), len(self._buf))
            if n:
                b[:n] = self._buf[:n]
                del self._buf[:n]
                return n
            return 0

        def close(self, session):
            self._closed = True
            super().close(session)

    gen_reader = _GenReader(stream_iter)
    # Tarfile in stream mode; yields members one-by-one
    tf = tarfile.open(fileobj=gen_reader, mode="r|*")
    return tf, gen_reader


def find_ansys_version_dir(container) -> str:
    """
    Stream the /ansys_inc archive until we find a path matching:
      ansys_inc/v###/CEI/BUILDINFO.txt
    Returns 'v###' or None if not found.
    """
    try:
        stream, stat = container.get_archive("/ansys_inc")
    except docker.errors.APIError:
        # /ansys_inc might not exist
        return ""

    tf, gen_reader = _iter_tar_members_from_stream(stream)

    version_dir = ""
    version_re = re.compile(r"^ansys_inc/(v[0-9]{3})")

    try:
        while True:
            member = tf.next()
            if member is None:
                break  # end of stream
            # Tar headers use forward slashes; names are relative to the requested path
            name = member.name
            m = version_re.match(name)
            if m:
                version_dir = str(m.group(1))
                break  # we can stop early
    finally:
        # Close the streaming reader to avoid pulling the remainder of the archive
        try:
            tf.close()
        except Exception:
            pass
        try:
            gen_reader.close()
        except Exception:
            pass

    return version_dir


def read_buildinfo(container, version_dir: str) -> bytes:
    """
    Fetch just the BUILDINFO.txt file as a small tar and extract its bytes.
    """
    target_path = f"/ansys_inc/{version_dir}/CEI/BUILDINFO.txt"
    stream, stat = container.get_archive(target_path)

    # The returned tar contains the single file; extract into memory
    file_bytes = io.BytesIO()
    # Accumulate minimally; typically tiny
    for chunk in stream:
        file_bytes.write(chunk)
    file_bytes.seek(0)
    text = b""
    with tarfile.open(fileobj=file_bytes, mode="r:*") as tf:
        for member in tf.getmembers():
            if member.isfile():
                f = tf.extractfile(member)
                if f:
                    text = f.read()
    return text


class DockerLauncher(Launcher):
    """Creates a ``Session`` instance using a copy of EnSight hosted in a Docker container.

    This class allows you to either attach to a `PIM <https://github.com/ansys/pypim>`_-launched
    Docker container hosting EnSight or launch a local Docker container hosting EnSight.
    gRPC connections to EnShell and EnSight are established. A PyEnSight ``Session`` instance
    is returned upon successful launch and connection.

    Parameters
    ----------
    data_directory : str, optional
        Host directory to make into the container at ``/data``.
        The default is ``None``.
    docker_image_name : str, optional
        Name of the Docker image to use. The default is ``None``.
    use_dev : bool, optional
        Whether to use the latest ``ensight_dev`` Docker image. The
        default is ``False``. However, this value is overridden if the
        name of a Docker image is specified for the ``docker_image_name``
        parameter.
    channel :
        Existing gRPC channel to a running ``EnShell`` instance provided by PIM.
    pim_instance :
        PyPIM instance if using PIM (internal). The default is ``None``.
    timeout : float, optional
        Number of seconds to try a gRPC connection before giving up.
        This parameter is defined on the parent ``Launcher`` class,
        where the default is ``120``.
    use_egl : bool, optional
        Whether to use EGL hardware for accelerated graphics. The platform
        must be able to support this hardware. This parameter is defined on
        the parent ``Launcher`` class, where the default is ``False``.
    use_sos : int, optional
        Number of EnSight servers to use for SOS (Server of Server) mode.
        This parameter is defined on the parent ``Launcher`` class, where
        the default is ``None``, in which case SOS mode is not used.
    additional_command_line_options: list, optional
        Additional command line options to be used to launch EnSight.
        Arguments that contain spaces are not supported.
    grpc_use_tcp_sockets :
        If using gRPC, and if True, then allow TCP Socket based connections
        instead of only local connections.
    grpc_allow_network_connections :
        If using gRPC and using TCP Socket based connections, listen on all networks.
    grpc_disable_tls :
        If using gRPC and using TCP Socket based connections, disable TLS.
    grpc_uds_pathname :
        If using gRPC and using Unix Domain Socket based connections, explicitly
        set the pathname to the shared UDS file instead of using the default.

    Examples
    --------
    >>> from ansys.pyensight.core import DockerLauncher
    >>> launcher = DockerLauncher(data_directory="D:\\data")
    >>> launcher.pull()
    >>> session = launcher.start()
    >>> session.close()

    WARNING:
    Overriding the default values for these options: grpc_use_tcp_sockets, grpc_allow_network_connections,
    and grpc_disable_tls
    can possibly permit control of this computer and any data which resides on it.
    Modification of this configuration is not recommended.  Please see the
    documentation for your installed product for additional information.
    """

    def __init__(
        self,
        data_directory: Optional[str] = None,
        docker_image_name: Optional[str] = None,
        use_dev: bool = False,
        channel: Optional[grpc.Channel] = None,
        pim_instance: Optional[Any] = None,
        grpc_use_tcp_sockets: Optional[bool] = False,
        grpc_allow_network_connections: Optional[bool] = False,
        grpc_disable_tls: Optional[bool] = False,
        grpc_uds_pathname: Optional[str] = None,
        **kwargs,
    ) -> None:
        """Initialize DockerLauncher."""
        super().__init__(**kwargs)

        self._data_directory = data_directory
        self._enshell_grpc_channel = channel
        self._grpc_use_tcp_sockets = grpc_use_tcp_sockets
        self._grpc_allow_network_connections = grpc_allow_network_connections
        self._grpc_disable_tls = grpc_disable_tls
        self._grpc_uds_pathname = grpc_uds_pathname
        self._service_uris: Dict[Any, str] = {}
        self._image_name: Optional[str] = None
        self._docker_client: Optional["DockerClient"] = None
        self._container: Optional["Container"] = None
        self._enshell: Optional[Any] = None
        self._pim_instance: Optional[Any] = pim_instance

        # EnSight session secret key
        self._secret_key: str = str(uuid.uuid1())
        # temporary directory
        # it's in the ephemeral container, so just use "ensight's"
        # home directory within the container
        self._session_directory: str = "/home/ensight"
        # the Ansys / EnSight version we found in the container
        # to be reassigned later
        self._ansys_version: Optional[str] = None
        # EnShell's log file
        self._enshell_log_file = None
        # pointer to the file service object if available
        self._pim_file_service = None

        logging.debug(
            f"DockerLauncher data_dir={self._data_directory}\n"
            + f"  image_name={self._image_name}\n"
            + f"  use_dev={use_dev}\n"
        )

        if self._enshell_grpc_channel and self._pim_instance:
            service_set = ["grpc_private", "http", "ws"]
            # if self._launch_webui:
            #    service_set.append("webui")
            if not set(service_set).issubset(self._pim_instance.services):
                raise RuntimeError(
                    "If channel is specified, the PIM instance must have a list of length 3 "
                    + "containing the appropriate service URIs. It does not."
                )
            # grab the URIs for the 3 required services passed in from PIM
            self._service_host_port = populate_service_host_port(
                self._pim_instance, {}, webui=self._launch_webui
            )
            # attach to the file service if available
            self._pim_file_service = get_file_service(self._pim_instance)
            # if using PIM, we have a query parameter to append to http requests
            if self._pim_instance is not None:
                d = {"instance_name": self._pim_instance.name}
                self._add_query_parameters(d)
            #
            return

        # EnShell gRPC port, EnSight gRPC port, HTTP port, WSS port
        # skip 1999 as that internal to the container is used to the container for the VNC connection
        num_ports = 4
        if self._launch_webui:
            num_ports += 1
        if self._vtk_ws_port:
            num_ports += 1
        ports = find_unused_ports(num_ports, avoid=[1999])
        if ports is None:  # pragma: no cover
            raise RuntimeError(
                "Unable to allocate local ports for EnSight session"
            )  # pragma: no cover
        self._service_host_port = {}
        self._service_host_port["grpc"] = ("127.0.0.1", ports[0])
        self._service_host_port["grpc_private"] = ("127.0.0.1", ports[1])
        self._service_host_port["http"] = ("127.0.0.1", ports[2])
        self._service_host_port["ws"] = ("127.0.0.1", ports[3])
        if self._launch_webui:
            self._service_host_port["webui"] = ("127.0.0.1", ports[4])
        # This option for the moment is only needed for testing purposes
        if self._vtk_ws_port:
            port = ports[5] if self._launch_webui else ports[4]
            self._service_host_port["vtk_ws"] = ("127.0.0.1", port)

        # get the optional user-specified image name
        # Note: the default name needs to change over time...  TODO
        self._image_name = "ghcr.io/ansys-internal/ensight"
        if use_dev:
            self._image_name = "ghcr.io/ansys-internal/ensight_dev"
        if docker_image_name:
            self._image_name = docker_image_name

        # Load up Docker from the user's environment
        self._docker_client = docker.from_env()

    def ansys_version(self) -> Optional[str]:
        """Get the Ansys version (three-digit string) found in the Docker container.

        Returns
        -------
        str
            Ansys version or ``None`` if not found or not started.

        """
        return self._ansys_version

    def pull(self) -> None:
        """Pull the Docker image.

        Raises
        ------
        RuntimeError
            If the Docker image couldn't be pulled.

        """
        pull_image(self._docker_client, self._image_name)

    def _get_container_env(self) -> Dict:
        # Create the environmental variables
        # Environment to pass into the container
        container_env = {
            "ENSIGHT_SECURITY_TOKEN": self._secret_key,
            "WEBSOCKETSERVER_SECURITY_TOKEN": self._secret_key,
            "ENSIGHT_SESSION_TEMPDIR": self._session_directory,
        }

        # If for some reason, the ENSIGHT_ANSYS_LAUNCH is set previously,
        # honor that value, otherwise set it to "pyensight".  This allows
        # for an environmental setup to set the value to something else
        # (e.g. their "app").
        if "ENSIGHT_ANSYS_LAUNCH" not in os.environ:
            container_env["ENSIGHT_ANSYS_LAUNCH"] = "container"
        else:
            container_env["ENSIGHT_ANSYS_LAUNCH"] = os.environ["ENSIGHT_ANSYS_LAUNCH"]

        if self._pim_instance is None:
            container_env["ANSYSLMD_LICENSE_FILE"] = os.environ["ANSYSLMD_LICENSE_FILE"]
            if "ENSIGHT_ANSYS_APIP_CONFIG" in os.environ:
                container_env["ENSIGHT_ANSYS_APIP_CONFIG"] = os.environ["ENSIGHT_ANSYS_APIP_CONFIG"]

        if self._launch_webui:
            container_env["SIMBA_WEBSERVER_TOKEN"] = self._secret_key
            container_env["FLUENT_WEBSERVER_TOKEN"] = self._secret_key

        return container_env

    def _fill_std_handle(self):
        """Periodically read enshell log contents and incrementally append to std_handle."""
        bytes_written = 0
        while self._enshell and self._enshell.is_connected():
            try:
                content = self.enshell_log_contents()
                if content and len(content) > bytes_written:
                    new_content = content[bytes_written:]
                    if isinstance(new_content, str):
                        new_content = new_content.encode("utf-8")
                    self._std_handle.write(new_content)
                    self._std_handle.flush()
                    bytes_written = len(content)
            except Exception:
                pass
            time.sleep(2)

    def start(self) -> "Session":
        """Start EnShell by running a local Docker EnSight image.

        Once this method starts EnShell, it connects over gRPC to EnShell running
        in the Docker container. Once connected, EnShell launches a copy of EnSight
        and WSS in the container. It then creates and binds a
        :class:`Session<ansys.pyensight.core.Session>` instance to the created
        EnSight gRPC connection and returns this instance.

        Returns
        -------
        object
            PyEnSight ``Session`` object instance.

        Raises
        ------
        RuntimeError
            Variety of error conditions.

        """
        tmp_session = super().start()
        if tmp_session:
            return tmp_session

        # Launch the EnSight Docker container locally as a detached container
        # initially running EnShell over the first gRPC port. Then launch EnSight
        # and other apps.

        # get the environment to pass to the container
        container_env = self._get_container_env()

        # Ports to map between the host and the container
        # If we're here in the code, then we're not using PIM
        # and we're not really using URIs where the hostname
        # is anything other than 127.0.0.1, so, we only need
        # to grab the port numbers.
        grpc_port = self._service_host_port["grpc"][1]
        ports_to_map = {
            str(self._service_host_port["grpc"][1])
            + "/tcp": str(self._service_host_port["grpc"][1]),
            str(self._service_host_port["grpc_private"][1])
            + "/tcp": str(self._service_host_port["grpc_private"][1]),
            str(self._service_host_port["http"][1])
            + "/tcp": str(self._service_host_port["http"][1]),
            str(self._service_host_port["ws"][1]) + "/tcp": str(self._service_host_port["ws"][1]),
        }
        if self._launch_webui:
            ports_to_map.update(
                {
                    str(self._service_host_port["webui"][1])
                    + "/tcp": str(self._service_host_port["webui"][1])
                }
            )
        if self._service_host_port.get("vtk_ws"):
            ports_to_map.update(
                {
                    str(self._service_host_port["vtk_ws"][1])
                    + "/tcp": str(self._service_host_port["vtk_ws"][1])
                }
            )
        # The data directory to map into the container
        data_volume = None
        if self._data_directory:
            data_volume = {self._data_directory: {"bind": "/data", "mode": "rw"}}

        # Start the container in detached mode with EnShell as a
        # gRPC server as the command
        #
        enshell_cmd = "-app -v 3 -grpc_server " + str(grpc_port)
        if self._grpc_use_tcp_sockets:
            enshell_cmd += " -grpc_use_tcp_sockets"
        if self._grpc_allow_network_connections:
            enshell_cmd += " -grpc_allow_network_connections"
        if self._grpc_disable_tls:
            enshell_cmd += " -grpc_disable_tls"
        if self._grpc_uds_pathname:
            enshell_cmd += " -grpc_uds_pathname " + self._grpc_uds_pathname

        use_egl = self._use_egl()

        logging.debug("Starting Container...\n")
        if data_volume:
            if use_egl:  # pragma: no cover
                if self._docker_client:
                    self._container = self._docker_client.containers.run(  # pragma: no cover
                        self._image_name,
                        command=enshell_cmd,
                        volumes=data_volume,
                        environment=container_env,
                        device_requests=[
                            docker.types.DeviceRequest(count=-1, capabilities=[["gpu"]])
                        ],
                        ports=ports_to_map,
                        tty=True,
                        detach=True,
                        auto_remove=True,
                        remove=True,
                        user="ensight:ensight",
                    )
            else:
                logging.debug(f"Running container {self._image_name} with cmd {enshell_cmd}\n")
                logging.debug(f"ports to map: {ports_to_map}\n")
                if self._docker_client:
                    self._container = self._docker_client.containers.run(
                        self._image_name,
                        command=enshell_cmd,
                        volumes=data_volume,
                        environment=container_env,
                        ports=ports_to_map,
                        tty=True,
                        detach=True,
                        auto_remove=True,
                        remove=True,
                        user="ensight:ensight",
                    )
                logging.debug(f"_container = {str(self._container)}\n")
        else:
            if use_egl:  # pragma: no cover
                if self._docker_client:  # pragma: no cover
                    self._container = self._docker_client.containers.run(
                        self._image_name,
                        command=enshell_cmd,
                        environment=container_env,
                        device_requests=[
                            docker.types.DeviceRequest(count=-1, capabilities=[["gpu"]])
                        ],
                        ports=ports_to_map,
                        tty=True,
                        detach=True,
                        auto_remove=True,
                        remove=True,
                        user="ensight:ensight",
                    )
            else:  # pragma: no cover
                logging.debug(
                    f"Running container {self._image_name} with cmd {enshell_cmd}\n"
                )  # pragma: no cover
                logging.debug(f"ports to map: {ports_to_map}\n")  # pragma: no cover
                if self._docker_client:  # pragma: no cover
                    self._container = self._docker_client.containers.run(  # pragma: no cover
                        self._image_name,
                        command=enshell_cmd,
                        environment=container_env,
                        ports=ports_to_map,
                        tty=True,
                        detach=True,
                        auto_remove=True,
                        remove=True,
                        user="ensight:ensight",
                    )
                # logging.debug(f"_container = {str(self._container)}\n")
        logging.debug("Container started.\n")
        avoid_grpc_check = os.environ.get("PYENSIGHT_DOCKER_AVOID_GRPC_CHECK")
        if not avoid_grpc_check:
            self._has_grpc_changes, internal_version = self._grpc_version_check()
            if not self._has_grpc_changes:
                warnings.warn(GRPC_WARNING_MESSAGE)
            if int(internal_version) < 271:
                self._liben_rest = False
            else:
                self._enable_rest_api = True
        else:
            self._enable_rest_api = True
            self._has_grpc_changes = True
        return self.connect()

    def _list_ansys_versions_from_image(self) -> List[str]:
        """List available Ansys version directories from the image using archives only.

        Returns
        -------
        list of str
            Version numbers like ["261", "260"]. Empty list if none found.
        """
        # Stream the tar headers and avoid downloading file contents
        if not self._container:
            return []
        try:
            bits, _ = self._container.get_archive("/ansys_inc")

            class _ChunkStream:
                def __init__(self, gen):
                    self._gen = gen
                    self._buf = b""
                    self._closed = False

                def read(self, size=-1):
                    if self._closed:
                        return b""
                    if size is None or size < 0:
                        # tarfile may request large reads; provide buffered then next chunk
                        if self._buf:
                            data = self._buf
                            self._buf = b""
                            return data
                        try:
                            return next(self._gen)
                        except StopIteration:
                            self._closed = True
                            return b""
                    # ensure at least size bytes
                    while len(self._buf) < size and not self._closed:
                        try:
                            self._buf += next(self._gen)
                        except StopIteration:
                            self._closed = True
                            break
                    data, self._buf = self._buf[:size], self._buf[size:]
                    return data

                def close(self):
                    self._closed = True

            stream = _ChunkStream(bits)
            # Use streaming mode to iterate headers only
            import tarfile

            tar = tarfile.open(mode="r|*", fileobj=stream)  # type: ignore[call-overload]
            versions: List[str] = []
            prefix = "ansys_inc/"
            for m in tar:  # streamed iteration over members
                # Only consider directory entries at top-level under ansys_inc
                name = m.name
                if not name.startswith(prefix):
                    continue
                rel = name[len(prefix) :]
                if not rel:
                    continue
                # Normalize to have trailing slash for dirs
                is_dir = m.isdir() or name.endswith("/")
                if not is_dir:
                    # Skip files; we don't want file payloads (stream mode avoids reading them)
                    continue
                # Immediate children have exactly one '/'
                if rel.count("/") == 1 and re.fullmatch(r"v[0-9]{3}/", rel):
                    versions.append(rel[1:4])
                # If we have collected a reasonable number, we can optionally break
                # but generally keep scanning headers; no file bodies are read.
            tar.close()
            stream.close()
            return sorted(set(versions), key=lambda s: int(s), reverse=True)
        except Exception:
            return []

    def _get_buildinfo_from_image(self) -> str:
        """Read /ansys_inc/vXXX/CEI/BUILDINFO.txt from the image using archives only.

        Returns
        -------
        str | None
            The file content, or None if unavailable.
        """

        version_dir = find_ansys_version_dir(self._container)
        if not version_dir:
            return ""
        content = read_buildinfo(self._container, version_dir)
        if not content:
            return ""
        try:
            text = content.decode("utf-8", errors="replace")
        except Exception:
            text = content.decode("latin1", errors="replace")
        return text

    def launch_webui(self, container_env_str):
        # Run websocketserver
        cmd = f"/ansys_inc/v{self._ansys_version}/FluidsOne/server/linx64/fluidsone"
        cmd += " --main-run-mode post"
        # websocket port - this needs to come first since we now have
        # --add_header as a optional arg that can take an arbitrary
        # number of optional headers.
        webui_port = self._service_host_port["webui"][1]
        grpc_port = self._service_host_port["grpc_private"][1]
        http_port = self._service_host_port["http"][1]
        ws_port = self._service_host_port["ws"][1]
        cmd += f" --server-listen-port {webui_port}"
        cmd += f" --server-web-roots /ansys_inc/v{self._ansys_version}/FluidsOne/web/ui"
        cmd += f" --ensight-grpc-port {grpc_port}"
        cmd += f" --ensight-html-port {http_port}"
        cmd += f" --ensight-ws-port {ws_port}"
        cmd += f" --ensight-session-directory {self._session_directory}"
        cmd += f" --ensight-secret-key {self._secret_key}"
        cmd += " --main-show-gui 'False'"
        logging.debug(f"Starting WebUI: {cmd}\n")
        ret = self._enshell.start_other(cmd, extra_env=container_env_str)
        if ret[0] != 0:  # pragma: no cover
            self.stop()  # pragma: no cover
            raise RuntimeError(f"Error starting WebUI: {cmd}\n")  # pragma: no cover

    def _exec_run(self, commands: Union[str, List[str]]):
        """Wrapper around the container exec run to try up to 5 times."""
        counter = 0
        if not self._container:
            raise RuntimeError("Exec run can be called only when the container is up.")
        while counter < 10:
            try:
                return self._container.exec_run(commands)
            except (requests.exceptions.ConnectionError, urllib3.exceptions.ProtocolError) as exc:
                counter += 1
                time.sleep(0.5)
                if counter == 10:
                    raise exc

    def _get_build_info(self):
        # The unit test has no container
        if not self._container:
            return "mock"
        res = self._exec_run(["sh", "-lc", "ls -1 /ansys_inc 2>/dev/null"])
        entries = [
            e.strip() for e in res.output.decode("utf-8", "replace").splitlines() if e.strip()
        ]
        vdir = None
        for e in entries:
            if re.fullmatch(r"v[0-9]{3}", e):
                vdir = e
                break
        path = f"/ansys_inc/{vdir}/CEI/BUILDINFO.txt"
        res2 = self._exec_run(["cat", path])
        return res2.output.decode("utf-8", errors="replace")

    def _grpc_version_check(self):
        text = self._get_buildinfo_from_image()
        if text == "mock":
            return True, 345
        internal_version, ensight_full_version = self._get_versionfrom_buildinfo(text)
        return grpc_version_check(internal_version, ensight_full_version), internal_version

    def connect(self):
        """Create and bind a :class:`Session<ansys.pyensight.core.Session>` instance
        to the created EnSight gRPC connection started by EnShell.

        This method is an internal method.

        Returns
        -------
        obj
            :class:`Session<ansys.pyensight.core.Session>` instance

        Raises
        ------
        RuntimeError:
            Variety of error conditions.
        """
        #
        #
        # Start up the EnShell gRPC interface
        self._enshell = launch_enshell_interface(
            self._enshell_grpc_channel,
            self._service_host_port["grpc"][1],
            self._timeout,
            self._secret_key,
            grpc_allow_network_connections=self._grpc_allow_network_connections,
            grpc_disable_tls=self._grpc_disable_tls,
            grpc_uds_pathname=self._grpc_uds_pathname,
            grpc_use_tcp_sockets=self._grpc_use_tcp_sockets,
            disable_grpc_options=not self._has_grpc_changes,
        )
        log_dir = "/data"
        if self._enshell_grpc_channel:  # pragma: no cover
            log_dir = "/work"

        if not self._enshell.is_connected():  # pragma: no cover
            self.stop()  # pragma: no cover
            raise RuntimeError("Can't connect to EnShell over gRPC.")  # pragma: no cover

        cmd = "set_no_reroute_log"
        ret = self._enshell.run_command(cmd)
        logging.debug(f"enshell cmd: {cmd} ret: {ret}\n")
        if ret[0] != 0:
            self.stop()
            raise RuntimeError(f"Error sending EnShell command: {cmd} ret: {ret}")

        files_to_try = [log_dir + "/enshell.log", "/home/ensight/enshell.log"]
        for f in files_to_try:  # pragma: no cover
            cmd = "set_debug_log " + f
            ret = self._enshell.run_command(cmd)
            if ret[0] == 0:
                self._enshell_log_file = f
                break
            else:
                logging.debug(f"enshell error; cmd: {cmd} ret: {ret}\n")

        if self._enshell_log_file is not None:  # pragma: no cover
            logging.debug(f"enshell log file {self._enshell_log_file}\n")

        cmd = "verbose 3"
        ret = self._enshell.run_command(cmd)
        logging.debug(f"enshell cmd: {cmd} ret: {ret}\n")
        if ret[0] != 0:  # pragma: no cover
            self.stop()  # pragma: no cover
            raise RuntimeError(
                f"Error sending EnShell command: {cmd} ret: {ret}"
            )  # pragma: no cover

        logging.debug("Connected to EnShell.  Getting CEI_HOME and Ansys version...\n")
        logging.debug(f"  _enshell: {self._enshell}\n\n")
        # Build up the command to run ensight via the EnShell gRPC interface

        self._cei_home = self._enshell.cei_home()
        self._ansys_version = self._enshell.ansys_version()
        print("CEI_HOME=", self._cei_home)
        print("Ansys Version=", self._ansys_version)

        logging.debug("Got them.  Starting EnSight...\n")

        use_egl = self._use_egl()

        # get the environment to pass to the container
        container_env_str = ""
        if self._pim_instance is not None:
            container_env = self._get_container_env()
            for i in container_env.items():
                container_env_str += f"{i[0]}={i[1]}\n"

        # Run EnSight
        ensight_env_vars = None
        if container_env_str != "":  # pragma: no cover
            ensight_env_vars = container_env_str  # pragma: no cover

        if use_egl:
            if ensight_env_vars is None:  # pragma: no cover
                ensight_env_vars = (
                    "LD_PRELOAD=/usr/local/lib64/libGL.so.1:/usr/local/lib64/libEGL.so.1"
                )
            else:
                ensight_env_vars += (  # pragma: no cover
                    "LD_PRELOAD=/usr/local/lib64/libGL.so.1:/usr/local/lib64/libEGL.so.1"
                )

        ensight_args = "-batch -v 3"

        if use_egl:
            ensight_args += " -egl"

        if self._use_sos:
            ensight_args += " -sos -nservers " + str(int(self._use_sos))

        ensight_args += " -grpc_server " + str(self._service_host_port["grpc_private"][1])

        if self._grpc_use_tcp_sockets:
            ensight_args += " -grpc_use_tcp_sockets"
        if self._grpc_allow_network_connections:
            ensight_args += " -grpc_allow_network_connections"
        if self._grpc_disable_tls:
            ensight_args += " -grpc_disable_tls"
        # Can't specify the same name; the default ought to be fine within the Docker Image
        # if self._grpc_uds_pathname:
        #    enshell_cmd += " -grpc_uds_pathname "+self._grpc_uds_pathname

        vnc_url = "vnc://%%3Frfb_port=1999%%26use_auth=0"
        ensight_args += " -vnc " + vnc_url
        if self._liben_rest:
            ensight_args += " -rest_server " + str(self._service_host_port["http"][1])
        if self._additional_command_line_options:
            ensight_args += " "
            ensight_args += " ".join(self._additional_command_line_options)

        logging.debug(f"Starting EnSight with args: {ensight_args}\n")
        if self._liben_rest:
            ensight_location = "/ansys_inc/v" + self._ansys_version + "/CEI/bin/ensight "
            ensight_args = ensight_location + ensight_args
            ret = self._enshell.start_other(ensight_args, extra_env=ensight_env_vars)
        else:
            ret = self._enshell.start_ensight(ensight_args, ensight_env_vars)
        if ret[0] != 0:  # pragma: no cover
            self.stop()  # pragma: no cover
            raise RuntimeError(
                f"Error starting EnSight with args: {ensight_args}"
            )  # pragma: no cover

        logging.debug("EnSight started.  Starting wss...\n")

        # Run websocketserver
        if not self._liben_rest:
            logging.debug(
                "WebSocketserver script not being launched. WS server must be launched manually.\n\n"
            )
            wss_cmd = "cpython /ansys_inc/v" + self._ansys_version + "/CEI/nexus"
            wss_cmd += self._ansys_version + "/nexus_launcher/websocketserver.py"
            # websocket port - this needs to come first since we now have
            # --add_header as a optional arg that can take an arbitrary
            # number of optional headers.
            wss_cmd += " " + str(self._service_host_port["ws"][1])
            #
            wss_cmd += " --http_directory " + self._session_directory
            # http port
            wss_cmd += " --http_port " + str(self._service_host_port["http"][1])
            # vnc port
            wss_cmd += f" --security_token {self._secret_key}"
            wss_cmd += " --client_port 1999"
            # optional PIM instance header
            if self._pim_instance is not None:
                # Add the PIM instance header. wss needs to return this optional
                # header in each http response.  It's how the Ansys Lab proxy
                # knows how to map back to this particular container's IP and port.
                wss_cmd += " --add_header instance_name=" + self._pim_instance.name
            # EnSight REST API
            if self._enable_rest_api:
                # grpc port
                wss_cmd += " --grpc_port " + str(self._service_host_port["grpc_private"][1])
                if self._grpc_use_tcp_sockets:
                    wss_cmd += " --grpc_use_tcp_sockets"
                if self._grpc_allow_network_connections:
                    wss_cmd += " --grpc_allow_network_connections"
                if self._grpc_disable_tls:
                    wss_cmd += " --grpc_disable_tls"
                if self._grpc_uds_pathname:
                    wss_cmd += " --grpc_uds_pathname"
                    wss_cmd += " " + self._grpc_uds_pathname
            # EnVision sessions
            wss_cmd += " --local_session envision 5"

            wss_env_vars = None
            if container_env_str != "":  # pragma: no cover
                wss_env_vars = container_env_str  # pragma: no cover

            logging.debug(f"Starting WSS: {wss_cmd}\n")
            ret = self._enshell.start_other(wss_cmd, extra_env=wss_env_vars)
            if ret[0] != 0:  # pragma: no cover
                self.stop()  # pragma: no cover
                raise RuntimeError(f"Error starting WSS: {wss_cmd}\n")  # pragma: no cover

            logging.debug("wss started.  Making session...\n")

        # build the session instance
        # WARNING: assuming the host is the same for grpc_private, http, and ws
        # This may not be true in the future if using PIM.
        # revise Session to handle three different hosts if necessary.
        use_sos = False
        if self._use_sos:
            use_sos = True
        if self._pim_instance is None:
            ws_port = self._service_host_port["ws"][1]
        else:
            ws_port = self._service_host_port["http"][1]  # pragma: no cover
        session = ansys.pyensight.core.session.Session(
            host=self._service_host_port["grpc_private"][0],
            grpc_port=self._service_host_port["grpc_private"][1],
            grpc_use_tcp_sockets=self._grpc_use_tcp_sockets,
            grpc_allow_network_connections=self._grpc_allow_network_connections,
            grpc_disable_tls=self._grpc_disable_tls,
            grpc_uds_pathname=self._grpc_uds_pathname,
            html_hostname=self._service_host_port["http"][0],
            html_port=self._service_host_port["http"][1],
            ws_port=ws_port,
            install_path=None,
            secret_key=self._secret_key,
            timeout=self._timeout,
            sos=use_sos,
            rest_api=self._enable_rest_api,
            webui_port=self._service_host_port["webui"][1] if self._launch_webui else None,
            disable_grpc_options=not self._has_grpc_changes,
        )
        session.launcher = self
        self._sessions.append(session)

        if self._launch_webui:
            self.launch_webui(container_env_str)
        if self._liben_rest:
            session._build_liben_vnc_ws(1999)
        logging.debug("Return session.\n")

        if self._std_handle:
            self._std_thread = Thread(target=self._fill_std_handle, daemon=True)
            self._std_thread.start()
        return session

    def close(self, session):
        """Shut down the launched EnSight session.

        This method closes all associated sessions and then stops the
        launched EnSight instance.

        Parameters
        ----------
        session : ``pyensight.Session``
            Session to close.

        Raises
        ------
        RuntimeError
            If the session was not launched by this launcher.

        """
        if self._enshell:
            if self._enshell.is_connected() and not self._liben_rest:  # pragma: no cover
                logging.debug("Killing WSS\n")
                command = 'pkill -f "websocketserver.py"'
                kill_env_vars = None
                container_env_str = ""
                if self._pim_instance is not None:
                    container_env = self._get_container_env()
                    for i in container_env.items():
                        container_env_str += f"{i[0]}={i[1]}\n"
                if container_env_str:  # pragma: no cover
                    kill_env_vars = container_env_str  # pragma: no cover
                ret = self._enshell.start_other(command, extra_env=kill_env_vars)
                if ret[0] != 0:  # pragma: no cover
                    pass
        return super().close(session)

    def stop(self) -> None:
        """Release any additional resources allocated during launching."""
        if self._enshell:
            if self._enshell.is_connected():  # pragma: no cover
                try:
                    logging.debug("Killing WSS\n")
                    command = 'pkill -f "websocketserver.py"'
                    kill_env_vars = None
                    container_env_str = ""
                    if self._pim_instance is not None:
                        container_env = self._get_container_env()
                        for i in container_env.items():
                            container_env_str += f"{i[0]}={i[1]}\n"
                    if container_env_str:  # pragma: no cover
                        kill_env_vars = container_env_str  # pragma: no cover
                    ret = self._enshell.start_other(command, extra_env=kill_env_vars)
                    if ret[0] != 0:  # pragma: no cover
                        pass
                    logging.debug("Stopping EnShell.\n")
                    self._enshell.stop_server()
                except Exception:  # pragma: no cover
                    pass  # pragma: no cover
                self._enshell = None
        #
        if self._container:
            try:
                logging.debug("Stopping the Docker Container (graceful, timeout=5).\n")
                try:
                    # try a short graceful stop
                    self._container.stop(timeout=5)
                except Exception:
                    try:
                        logging.debug("Graceful stop failed, killing container.\n")
                        self._container.kill()
                    except Exception:
                        logging.debug("Container kill failed.\n")
            except Exception:
                logging.debug("Error while stopping/killing container.\n")
            try:
                logging.debug("Removing the Docker Container.\n")
                self._container.remove(force=True)
            except Exception:
                logging.debug("Error removing container.\n")
            self._container = None

        if self._pim_instance is not None:
            logging.debug("Deleting the PIM instance.\n")
            self._pim_instance.delete()
            self._pim_instance = None
        super().stop()

    def file_service(self) -> Optional[Any]:
        """Get the PIM file service object if available."""
        return self._pim_file_service

    def _is_system_egl_capable(self) -> bool:
        """Check if the system is EGL capable.

        Returns
        -------
        bool
            ``True`` if the system is EGL capable, ``False`` otherwise.
        """
        if self._is_windows():
            return False  # pragma: no cover

        # FIXME: MFK, need to figure out how we'd do this
        # with a PIM managed system such as Ansys Lab
        if self._pim_instance is not None:
            return False

        try:  # pragma: no cover
            subprocess.check_output("nvidia-smi")
            return True
        except (subprocess.CalledProcessError, FileNotFoundError):
            return False

    def enshell_log_contents(self) -> Optional[str]:
        """Get the contents of the EnShell log if possible.

        Returns
        -------
        str
           Contents of the log or ``None``.
        """
        if self._enshell_log_file is None:  # pragma: no cover
            return None  # pragma: no cover

        if self._container is not None:
            try:
                # docker containers allow copying from a container to the host
                # a file, files, or a directory.  it arrives as a tar file.
                # we're grabbing just the log file, but we still need to
                # extract it from the tar file and then put the contents
                # in the string we're returning
                from io import BytesIO
                import tarfile

                bits, stat = self._container.get_archive(self._enshell_log_file)
                file_obj = BytesIO()
                for chunk in bits:
                    file_obj.write(chunk)
                file_obj.seek(0)
                tar = tarfile.open(mode="r", fileobj=file_obj)
                member = tar.getmembers()
                text = tar.extractfile(member[0])
                s = text.read().decode("utf-8")
                text.close()
                return s
            except Exception as e:  # pragma: no cover
                logging.debug(f"Error getting EnShell log: {e}\n")  # pragma: no cover
                return None  # pragma: no cover

        fs = self.file_service()  # pragma: no cover
        if fs is not None:  # pragma: no cover
            try:
                fs.download_file("enshell.log", ".")
                f = open("enshell.log")
                s = f.read()
                f.close()
                return s
            except Exception:
                return None
