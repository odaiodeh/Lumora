"""Own one isolated Zero-Vault Kubernetes test namespace without mutating global kubeconfig."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from kubernetes import client, config
from runengine.invocation.config import K8sRunnerConfig

from lumora.async_work import await_owned
from support.deployment_backend import DeploymentBackend, NetworkEndpoint, ReceiverEvidence


@asynccontextmanager
async def backend() -> AsyncIterator[DeploymentBackend]:
    context, image = (
        os.environ[name] for name in ("LUMORA_TEST_K8S_CONTEXT", "LUMORA_TEST_K8S_IMAGE")
    )
    kubeconfig = os.environ.get("LUMORA_TEST_KUBECONFIG")
    namespace = "lumora-e2e-" + uuid4().hex[:16]
    api = await asyncio.to_thread(
        config.new_client_from_config, config_file=kubeconfig, context=context
    )
    core, batch = client.CoreV1Api(api), client.BatchV1Api(api)
    created = False
    try:
        await asyncio.to_thread(
            core.create_namespace,
            client.V1Namespace(
                metadata=client.V1ObjectMeta(name=namespace, labels={"lumora-e2e-owner": namespace})
            ),
        )
        created = True
        await asyncio.to_thread(
            core.create_namespaced_service_account,
            namespace,
            client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(name="receiver"),
                automount_service_account_token=False,
            ),
        )

        async def inspect_receiver() -> ReceiverEvidence:
            async with asyncio.timeout(45):
                while True:
                    pods = await asyncio.to_thread(core.list_namespaced_pod, namespace)
                    for pod in pods.items:
                        statuses = pod.status.container_statuses or []
                        if not statuses or not statuses[0].image_id:
                            continue
                        container = pod.spec.containers[0]
                        sec = container.security_context
                        return ReceiverEvidence(
                            namespace=namespace,
                            pod=pod.metadata.name,
                            image=container.image,
                            image_id=statuses[0].image_id,
                            non_root=bool(sec and sec.run_as_non_root),
                            host_access=bool(
                                pod.spec.host_network
                                or pod.spec.host_pid
                                or pod.spec.host_ipc
                                or any(v.host_path for v in pod.spec.volumes or [])
                            ),
                            mounted_secrets=any(
                                v.secret or v.projected for v in pod.spec.volumes or []
                            ),
                            automount_sa_token=bool(pod.spec.automount_service_account_token),
                            environment_names=frozenset(v.name for v in container.env or []),
                        )
                    await asyncio.sleep(0.05)

        async def assert_clean() -> None:
            async with asyncio.timeout(30):
                while True:
                    jobs = await asyncio.to_thread(batch.list_namespaced_job, namespace)
                    pods = await asyncio.to_thread(core.list_namespaced_pod, namespace)
                    if not jobs.items and not pods.items:
                        return
                    await asyncio.sleep(0.2)

        target = K8sRunnerConfig(
            image=image,
            namespace=namespace,
            service_account="receiver",
            kubeconfig_path=kubeconfig,
            kubeconfig_context=context,
            timeout=90,
            labels={"lumora-e2e-owner": namespace},
            env={"LUMORA_TEST_NAMESPACE": namespace},
        )

        @asynccontextmanager
        async def configured(
            endpoints: tuple[NetworkEndpoint, ...],
        ) -> AsyncIterator[K8sRunnerConfig]:
            del endpoints
            yield target

        yield DeploymentBackend(
            "k8s",
            target,
            assert_clean,
            configured,
            namespace,
            inspect_receiver,
        )
    finally:
        try:
            if created:
                await await_owned(asyncio.to_thread(core.delete_namespace, namespace))
        finally:
            await await_owned(asyncio.to_thread(api.close))
