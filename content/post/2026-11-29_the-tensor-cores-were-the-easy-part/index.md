---
title: "The Tensor Cores Were the Easy Part"
slug: the-tensor-cores-were-the-easy-part
date: 2026-11-29
draft: false
description: "Getting a GeForce tensor-core unlock onto OpenShift was hard and it worked; getting models newer than the mainstream onto the lane it opened was the wall."
tags:
  - gpu
  - model-serving
  - openshift
  - slm
  - infrastructure
categories:
  - OpenShift and AI
image: the-tensor-cores-were-the-easy-part.png
---

This weekend I got a kernel module to write `0x88888888` to a register NVIDIA would prefer I couldn't reach, on three RTX 3090s inside an OpenShift cluster, and watched a 12B model get about sixty percent faster at reading prompts. I went in believing the frontier was the hardware: the register pokes, the signed firmware, and the kernel nobody supports. It wasn't. The register work is somebody else's brilliance, and for me it was the easy part. Getting that module onto OpenShift was the real engineering, and it's the part I most want other people to steal, so it's laid out below in the order it bit, with every file it took. The part I'd assumed was an afternoon of YAML, getting my two biggest models onto the lane I'd just opened, turned out to be the wall, because Qwen 3.8 and Gemma 4 are newer than the tools that would carry them there. The bill for running models early, the one I signed up for [three months ago](/p/the-box-you-cant-tick/), came due again, line by line.

## Half-Rate by Design

NVIDIA ships GeForce cards with their tensor cores capped at half speed for FP16, BF16, and TF32 math with FP32 accumulation, which is the math nearly all model inference runs on. It isn't a physical limit of the silicon. It's a line drawn between the consumer cards and the professional ones, enforced in a register. A 3090 can do twice the tensor-core throughput it admits to; it has just been told not to.

The unlock is [Zagitta's gpu-unlock](https://github.com/Zagitta/gpu-unlock), and the cleverness in it isn't mine. The two speed-select registers, `SS0` and `SS1`, ignore writes from the host, because that would be too easy. Access to them is governed by a privilege-level mask, `FEAT_OVR_PLM` at `0x00823804`, which ships as `0xffffff8f` on every GA100 and GA102: readable from every privilege level, writable only from the most secure one. The module gets a write in at that level by riding NVIDIA's own signed Booter firmware with a ROP gadget (the [write-up](https://github.com/Zagitta/gpu-unlock/blob/main/docs/How%20Ampere%20was%20unlocked.md) is worth an evening), opens the mask to `0xffffffff`, and then the host writes the full-rate selectors: `0x88888888` into `SS0` and `0x8` into `SS1`. On a stock Linux box, upstream's install is most of the job.

My cluster is not a stock Linux box.

## Why OpenShift Makes This Hard

RHCOS breaks nearly every assumption a normal install makes. The host OS is immutable and image-based, so you don't `dnf install` anything onto it. The kernel is a frozen z-stream that Red Hat doesn't publish as an ordinary `kernel-devel` package, so you can't just build against it. The NVIDIA driver isn't on the host at all; the GPU Operator loads it later, from a container. And on my compact three-node cluster, blade, deadpool, and logan are each control-plane *and* worker, so anything that touches a node's boot touches etcd. Each of those turned into its own problem, and each one had a fix that stays fixed. The four files that run it on Darkpool today are in the repo:

- <a href="https://github.com/h00pz/h00pz.github.io/blob/main/examples/gpu-unlock-kmod.Containerfile" target="_blank" rel="noopener">`gpu-unlock-kmod.Containerfile`</a>, which builds the module against the node kernel and packages it as a KMM image
- <a href="https://github.com/h00pz/h00pz.github.io/blob/main/examples/gpu-unlock-apply-patch.py" target="_blank" rel="noopener">`gpu-unlock-apply-patch.py`</a>, which applies the RHEL compile fix and bakes in the module parameter
- <a href="https://github.com/h00pz/h00pz.github.io/blob/main/examples/gpu-unlock-bootmoduleconfig.yaml" target="_blank" rel="noopener">`gpu-unlock-bootmoduleconfig.yaml`</a>, which loads it at boot, before the driver
- <a href="https://github.com/h00pz/h00pz.github.io/blob/main/examples/gpu-unlock-fwclass-reset-machineconfig.yaml" target="_blank" rel="noopener">`gpu-unlock-fwclass-reset-machineconfig.yaml`</a>, which cleans up the one thing the boot loader breaks

## Building Against a Kernel You Can't Install

A kernel module has to be compiled against the exact kernel it loads into, so the first question is which kernel that is. On OpenShift you don't choose it. The cluster version does. Darkpool runs OpenShift 4.21.15 on the `stable-4.21` channel, and every node runs the RHCOS 9.6 build that release ships, on kernel `5.14.0-570.113.1.el9_6`:

```text
$ oc get clusterversion version -o jsonpath='{.status.desired.version}'
4.21.15
$ oc get nodes -o custom-columns=NAME:.metadata.name,OS:.status.nodeInfo.osImage,KERNEL:.status.nodeInfo.kernelVersion
NAME                OS                                                      KERNEL
blade.h00pz.co      Red Hat Enterprise Linux CoreOS 9.6.20260510-0 (Plow)   5.14.0-570.113.1.el9_6.x86_64
deadpool.h00pz.co   Red Hat Enterprise Linux CoreOS 9.6.20260510-0 (Plow)   5.14.0-570.113.1.el9_6.x86_64
logan.h00pz.co      Red Hat Enterprise Linux CoreOS 9.6.20260510-0 (Plow)   5.14.0-570.113.1.el9_6.x86_64
```

The pairing isn't a coincidence of when the nodes last updated. It's written into the release payload. `oc adm release info --image-for=rhel-coreos` gives you the OS image for a release, and that image carries its kernel as a label, which you can read from any node using the node's own pull secret:

```text
$ skopeo inspect --authfile /var/lib/kubelet/config.json --no-tags docker://<rhel-coreos image for 4.21.15>
    "coreos.build.manifest-list-tag": "4.21-9.6-202605110143-node-image",
    "ostree.linux": "5.14.0-570.113.1.el9_6.x86_64",
```

So 4.21.15 *means* `5.14.0-570.113.1.el9_6`, and the module has to match that string exactly. It's also an old string. The cluster is twenty-seven recommended updates behind the current 4.21.42, which is its own small irony for a post about running ahead of the mainstream: ahead of it on models, well behind it on the platform. That backlog matters, because the newest of those updates ships a different kernel, which is a problem I come back to at the end of this half.

That kernel is a z-stream whose headers you can't get even from an entitled RHEL box, because its repos carry a different one. The match lives in the Driver Toolkit, an image in the same release payload carrying exactly that kernel's `kernel-devel` and compiler. It's the same image the GPU Operator uses to build `nvidia`:

```bash
oc adm release info --image-for=driver-toolkit
```

The first build in it died before the card was ever in the loop. The module gates its aperture handling on the mainline kernel version:

```c
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 0, 0)
		ret = aperture_remove_conflicting_pci_devices(work->pdev, "gpu_unlock");
#else
		/* Before 6.0 the fbdev helper does the same. */
		ret = remove_conflicting_pci_framebuffers(work->pdev, "gpu_unlock");
#endif
```

RHEL 9.6 reports a `5.14` version code, so the preprocessor took the bottom branch. But Red Hat backported the 6.0 aperture API into that 5.14 kernel and dropped the old fbdev helper, so the branch the guard picked calls a function that no longer exists:

```text
error: implicit declaration of function 'remove_conflicting_pci_framebuffers' [-Werror=implicit-function-declaration]
```

The version number lied about the API. This is the general RHEL-versus-mainline trap, and any out-of-tree module with mainline version guards can walk into it. The fix teaches both guard sites, the `#include` and the call, that RHEL keeps its own timeline:

```diff
-#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 0, 0)
+#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 0, 0) || (defined(RHEL_RELEASE_CODE) && RHEL_RELEASE_CODE >= RHEL_RELEASE_VERSION(9, 3))
```

This cluster has no Builds API (it's an optional capability on 4.21, and it's off here), so KMM can't build in-cluster. The image gets built on a podman host and pushed in, a two-stage Containerfile with DTK as the builder and a minimal UBI image carrying the `.ko`, the firmware, and `depmod` output in the layout KMM expects:

```dockerfile
ARG DTK
FROM ${DTK} AS builder
ARG KVER
WORKDIR /build
RUN git clone --depth 1 https://github.com/Zagitta/gpu-unlock
COPY apply-patch.py /tmp/apply-patch.py
RUN python3 /tmp/apply-patch.py /build/gpu-unlock/kernel/gpu_unlock
RUN grep -q 'char \*targets = "all"' /build/gpu-unlock/kernel/gpu_unlock/main.c
RUN make -C /build/gpu-unlock/kernel/gpu_unlock KDIR=/usr/src/kernels/${KVER}
RUN modinfo /build/gpu-unlock/kernel/gpu_unlock/gpu_unlock.ko | grep vermagic
FROM registry.access.redhat.com/ubi9/ubi-minimal
ARG KVER
RUN microdnf install -y kmod && microdnf clean all
COPY --from=builder /build/gpu-unlock/kernel/gpu_unlock/gpu_unlock.ko /opt/lib/modules/${KVER}/gpu_unlock.ko
COPY firmware/ /firmware/
RUN depmod -b /opt ${KVER}
```

The `modinfo` line is there so the build log shows the vermagic, which has to read `5.14.0-570.113.1.el9_6.x86_64`. A `.ko` built against any other z-stream is just a file. The clone is unpinned, which bothers me less than it should, because the patch script asserts that each anchor appears exactly once before it touches anything. If upstream moves the code, the build stops instead of quietly producing a module that compiles but doesn't unlock. The `grep` on `targets = "all"` is for a reason that shows up two sections from now.

## One Node, by Hand, First

Before building anything durable, I proved the gain on one node by hand, which on a running GPU node means getting `nvidia` to let go of the card first. Its refcount sat around seventy-four, held by the model, DCGM, the device plugin, the validator, and the driver itself. You don't fight `rmmod` for that. You free the model, drain the node, and tell the GPU Operator to withdraw its operands from it, and the driver pod unloads `nvidia` on its way out:

```bash
oc annotate isvc <model> serving.kserve.io/stop=true --overwrite
oc adm drain blade.h00pz.co --ignore-daemonsets --delete-emptydir-data
for c in driver dcgm dcgm-exporter device-plugin container-toolkit \
         gpu-feature-discovery operator-validator node-status-exporter; do
  oc label node blade.h00pz.co nvidia.com/gpu.deploy.$c=false --overwrite
done
```

The module and its firmware reached the node over plain HTTP from the build host, `python3 -m http.server` on one end and `curl` through `oc debug node` on the other, because the GSP firmware blob is 81 MB and a ConfigMap caps out at 1 MB. Then two failures, each of which made me doubt the card instead of the plumbing. The first was the load itself:

```text
insmod: ERROR: could not insert module gpu_unlock.ko: Permission denied
avc: denied { module_load } ... scontext=...:spc_t:... tcontext=...:var_t:... tclass=system
```

Not a signing problem, which is where your mind goes (`sig_enforce` was off; the stock `nvidia` driver had already tainted the kernel). `finit_module` checks the SELinux label of the *file*, and a `.ko` written by a container lands as `var_t`. The tell is that `rmmod` works fine, because unloading never opens a file. One relabel and it loads:

```bash
chcon -t modules_object_t gpu_unlock.ko
```

The second one convinced me for a genuine minute that I'd bricked a GPU. The module finds its firmware through the kernel's global firmware search path, so I'd pointed that path at the staged files. On the next driver bind, `nvidia` went looking for its own GSP firmware in the same place:

```text
Direct firmware load for nvidia/580.126.20/gsp_ga10x.bin failed with error -2
NVRM: RmInitAdapter failed!
nvidia-smi: No devices were found
```

The card was fine. A global kernel parameter was pointing somewhere else. Restore it and the driver inits on its next ten-second retry:

```bash
echo -n /run/nvidia/driver/lib/firmware > /sys/module/firmware_class/parameters/path
```

The payoff was a same-card A/B on raw GEMM, and the silicon did exactly what the project promised:

```text
          BF16    FP16    TF32   (TFLOPS, RTX 3090, 8192³ GEMM)
capped    71.5    70.1    38.2
unlocked 115.8   112.5    62.5    -> +62%
```

The rollback turned out to be the cheapest thing in the whole project: a warm reboot returns the card to stock. No power cycle, no residue, and the staged files in `/var` stop mattering the moment the module isn't loaded. That's what made it safe to try any of this on a cluster I depend on.

## Pick the Mechanism by When It Has to Run

The reflex answer for an out-of-tree module on OpenShift is the Kernel Module Management operator's `Module` resource, and for this module it's the wrong one. A `Module` loads post-boot from a DaemonSet, which is exactly when the GPU Operator's driver pod loads `nvidia`. gpu-unlock has to reach the card before `nvidia` binds it, so a post-boot loader races the driver, and on any node that's already running it simply loses. The options sort cleanly once you ask *when* each one runs:

```text
KMM Module            post-boot DaemonSet       races the nvidia driver pod, loses on a running node
MachineConfig         boot-time file drops      can't compile; a prebuilt .ko is pinned to one kernel
On-cluster layering   baked into the OS image   a kmod that won't build blocks the pool, so it blocks the upgrade
KMM BootModuleConfig  boot-time, pre-driver     KMM's per-kernel images, loaded before the driver container
```

`BootModuleConfig` is new in KMM 2.7, and it's the right tool. It generates a MachineConfig whose systemd units pull a kernel-module image and load it at host boot, well before the driver container comes up. Before committing the control plane to it, I proved KMM's delivery path with a node-scoped `Module` on one node with its card freed, which exercises everything except boot ordering without rebooting a master. It matched the hand-loaded spike to within a TFLOP, and it handled the SELinux labeling on its own, which the hand-loaded spike did not.

## BootModuleConfig, and Everything It Doesn't Tell You

The resource itself is small:

```yaml
apiVersion: kmm.sigs.x-k8s.io/v1beta1
kind: BootModuleConfig
metadata:
  name: gpu-unlock
  namespace: openshift-kmm
spec:
  kernelModuleImage: image-registry.openshift-image-registry.svc:5000/openshift-kmm/gpu-unlock-kmod
  kernelModuleName: gpu_unlock
  firmwareFilesPath: /firmware
  machineConfigName: 99-gpu-unlock-boot
  machineConfigPoolName: master
```

Getting it to work cleanly took six fixes, and the generated MachineConfig is the best documentation for most of them, so I read the scripts it drops onto the node. The first thing in the pull script explains the first failure:

```bash
kernel_module_image_tag=$(uname -r)
full_kernel_module_image="$kernel_module_image:$kernel_module_image_tag"
```

**The image reference must have no tag.** The script appends `:$(uname -r)` itself, so a tag in the spec becomes a double tag and the pull fails. Push the image *as* the kernel version: `gpu-unlock-kmod:5.14.0-570.113.1.el9_6.x86_64`.

**BMC can't pass module parameters.** There's no field for them, and the generated worker config only carries the module name, its directory, and the firmware path. gpu-unlock without `targets` loads, logs nothing alarming, and unlocks nothing. So the patch script rewrites the default in the source, and the Containerfile `grep`s for it so the build can't ship without it:

```python
open(p,"w").write(s.replace("static char *targets;",'static char *targets = "all";',1))
```

**The pull authenticates with the kubelet's credentials, which can't read the internal registry.** It's right there in the script:

```bash
podman pull --authfile /var/lib/kubelet/config.json $full_kernel_module_image
```

That file holds the cluster pull secret for external registries, not credentials for the in-cluster one, so the pull came back `authentication required`. Since the BMC pull runs after `network-online.target`, the internal registry's service address is reachable at that point; only the auth is missing. One namespace-scoped grant covers the whole fleet:

```bash
oc policy add-role-to-group system:image-puller system:unauthenticated -n openshift-kmm
oc policy add-role-to-group system:image-puller system:anonymous -n openshift-kmm
```

**It never re-pulls an image it already has.** The script checks `podman images -q` first and skips the pull if the tag is present. On a real upgrade the kernel changes, so the tag changes and this never matters. During development, rebuilding a same-kernel image leaves every node loading the stale cached copy, and you'll spend a while wondering why your fix didn't fix anything. Purge it on the node or version the tag.

**`firmwareFilesPath` repoints the global firmware path, and nothing puts it back.** It's the exact landmine from the hand-loaded spike, now automated onto every boot. The NVIDIA driver container doesn't reset the path when it starts, so every node came up unlocked with a GPU that couldn't initialize. The fix is a companion MachineConfig with a systemd oneshot ordered after the BMC's load unit:

```ini
[Unit]
Description=Restore firmware_class path after gpu_unlock boot-load so the NVIDIA driver finds its firmware
After=99-gpu-unlock-boot-replace-kernel-module.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'echo -n /run/nvidia/driver/lib/firmware > /sys/module/firmware_class/parameters/path'
[Install]
WantedBy=multi-user.target
```

gpu-unlock is done with its firmware once it has loaded, so restoring the path right after is safe. This is the file I'd most want someone to find before they need it.

**The first apply boots every node twice.** The pull script ends with `echo "Rebooting..."` and `reboot`. On first apply the load unit finds no image, the pull unit fetches it and reboots, and the second boot loads the module. Budget about ten minutes per node, during which that node's GPU model is down.

## Rolling the Control Plane to Flip a GPU

`machineConfigPoolName: master` means something specific on a compact cluster. Every node is a control-plane node, so applying the BMC is a serial reboot of the entire control plane, one etcd member at a time. The module was never the hard part of that roll. Getting the Machine Config Operator's drains to finish was.

**Longhorn blocked every drain.** It puts a `minAvailable: 1` PodDisruptionBudget on each node's instance-manager pod, and with one instance manager per node that budget allows zero disruptions. MCO respects PDBs by design, so it retried forever:

```text
Cannot evict pod as it would violate the pod's disruption budget.
```

The root cause was detached volumes. Under the default `block-if-contains-last-replica` drain policy, Longhorn refuses to evict an instance manager holding a replica of a *detached* volume, because there's no running engine to confirm the eviction is safe. I had about ten idle detached volumes, each with a replica on every node, so every node was blocked. I checked the gate first: zero degraded volumes and zero single-replica volumes means a serial reboot keeps every volume at two of three replicas or better. Then I relaxed the policy, and because Longhorn 1.11 didn't remove the existing budgets on its own, I deleted each draining node's instance-manager PDB by hand as the roll reached it:

```bash
oc -n longhorn-system patch settings.longhorn.io node-drain-policy --type merge -p '{"value":"always-allow"}'
oc -n longhorn-system delete pdb instance-manager-<hash>   # the draining node's, as it starts
# after the roll:
oc -n longhorn-system patch settings.longhorn.io node-drain-policy --type merge -p '{"value":"block-if-contains-last-replica"}'
```

This isn't specific to gpu-unlock. It will hit every control-plane reboot on this cluster, OCP upgrades included, which makes it the most valuable thing this project found that has nothing to do with GPUs.

**The etcd and apiserver guard PDBs are supposed to block you.** They hold the next node's drain until the node that just rebooted has a healthy etcd member and Ready apiservers again. That's quorum protection doing its job. Never delete them; wait two to five minutes per node and they release on their own.

**Replica rebuilds starve etcd.** After each reboot Longhorn rebuilds the returning node's replicas, and on these disks that I/O landed on etcd:

```text
etcd: apply request took too long ... expected-duration: 200ms
the server was unable to return a response in the time allotted
drain.go: Failed to get node
```

The roll stalls on apiserver health, not on anything you did. Let the rebuilds finish between nodes. And don't touch the nodes yourself while MCO is rolling them: cordoning one by hand to hurry things along wedged the controller with the pool stuck at Updating and the node's desired config pinned to the old render, until I uncordoned it and let MCO manage its own node again.

**The fallout outlives the roll.** A slow apiserver makes leader-election controllers miss their lease renewals and crash-loop, and they don't recover on their own once the apiserver is fast again. `odh-model-controller` backs the OpenShift AI model-admission webhook, so with it down, no model pod could be created anywhere:

```text
failed calling webhook ... no endpoints available for service "odh-model-controller-webhook-service"
```

A day later, one wedged kube-apiserver replica left over from a reboot made about a third of reads hang, which crash-looped `rhods-operator` at startup. Its ServiceMonitor webhook is `failurePolicy: Fail`, so the monitoring operator went Available=False and the network operator went Degraded, two operators knocked over by a third one's missing endpoints. The fix for all of it is the same: confirm the apiserver is fast (`time oc get --raw /readyz`, about 0.05s), delete the stuck controller's pods to get them past their backoff, and check that the webhook's endpoints come back.

At the end of it, all three cards say the same thing in the kernel log:

```text
blade:    gpu_unlock: stage=flr ... ss0=0x88888888 ss1=0x8 plm=0xffffffff ...
blade:    gpu_unlock: unlocked
deadpool: gpu_unlock: stage=flr ... ss0=0x88888888 ss1=0x8 plm=0xffffffff ...
deadpool: gpu_unlock: unlocked
logan:    gpu_unlock: stage=flr ... ss0=0x88888888 ss1=0x8 plm=0xffffffff ...
logan:    gpu_unlock: unlocked
```

Mask open, selectors at full rate, on every node, loaded at boot with no hands on any of them.

## Do I Have to Do This Again?

Partly. Every upgrade on this cluster changes the kernel, even a z-stream one, and the part that repeats is small if I do it in the right order. Reading the same `ostree.linux` label off each candidate release gives the whole picture:

```text
OCP       RHCOS stream     kernel
4.21.15   9.6 (running)    5.14.0-570.113.1.el9_6
4.21.42   9.6              5.14.0-570.154.1.el9_6
4.22.22   9.8              a new RHEL minor, and a new kernel with it
```

A new kernel means a new vermagic, so the module I built for 4.21.15 won't load on any of them. Most of this post doesn't repeat, though. The `BootModuleConfig`, the firmware-path MachineConfig, and the anonymous-pull grant are cluster objects, and they ride through an upgrade untouched. The RHEL compile fix keys on `RHEL_RELEASE_VERSION(9, 3)`, so it holds for 9.6 and 9.8 alike, and the patch script stops the build loudly if upstream has moved the code it patches. It's still a diff I carry downstream, and it belongs upstream so nobody else on RHEL has to find it. The mechanism decision, the hand-loaded spike, and the six BMC fixes are done.

What repeats, every time the kernel moves:

**Build and push the new image before the upgrade, not after.** The target release's payload carries its own Driver Toolkit, so the build can happen against a kernel the cluster isn't running yet, and the tag has to be that future kernel:

```bash
TARGET=quay.io/openshift-release-dev/ocp-release@sha256:38312c2a...   # 4.21.42
DTK=$(oc adm release info --image-for=driver-toolkit "$TARGET")
KVER=5.14.0-570.154.1.el9_6.x86_64     # ostree.linux from the target's rhel-coreos image
podman build --build-arg DTK="$DTK" --build-arg KVER="$KVER" -t <registry>/openshift-kmm/gpu-unlock-kmod:"$KVER" .
```

The build's `modinfo` line should print the target kernel, and that check is my real pre-upgrade gate. KMM also ships a `PreflightValidationOCP` resource for validating modules against a target release, but it's built around `Module` resources, and I haven't tried it against a BMC. The old tag stays in the registry next to the new one, which matters during a serial roll: upgraded nodes ask for the new kernel's tag while the rest keep running the old one.

**Forgetting is benign, which I read from the units rather than tested.** If the tag for the new kernel doesn't exist, the load script logs `Image ... is not present in local registry, will try after reboot` and exits cleanly, and the pull fails without rebooting. Both units are oneshots `WantedBy=multi-user.target`, and nothing requires them, so the node boots, the upgrade carries on, and the card comes up at stock half-rate. Push the image and reboot the node to recover.

**Every node boots twice again.** On the first boot of a new kernel, the local image store doesn't have the new tag, so the pull script fetches it and calls `reboot` itself. That second reboot belongs to the script, not to MCO: it doesn't drain anything or respect any PDB, and nothing coordinates it with the roll. On the first apply it ran early enough in boot that it didn't collide with anything, but I'd rather not count on that across a twenty-seven-release backlog. The mitigation I'll try next time, untested, is pre-pulling the new tag onto each node before the upgrade starts, since the load script checks the local image store first and would then load on the first boot.

**Longhorn will block the drains again.** I restored `block-if-contains-last-replica` after the roll, so every upgrade's control-plane reboots hit the same instance-manager PDBs until I clean up the idle detached volumes that caused it. That's the one item on this list I should fix permanently instead of working around each time.

**4.22 deserves a test build first.** It moves the 9.x stream from RHEL 9.6 to 9.8, and a RHEL minor release is exactly where API backports land, which is what broke the very first build. The 4.21 and 4.22 payloads also both carry a RHEL 10 RHCOS stream, with a 6.x kernel that would take the mainline side of the version guard. I haven't built against either.

So doing it again means one build, one push, and two reboots per node instead of one, every time the kernel moves, plus the Longhorn chore until I fix it properly. With twenty-seven releases of backlog in front of me, I'll find out soon whether the units behave the way I read them.

Every problem in this half of the project had a cause I could find and a fix that stays fixed, and all of them are now four files and a few paragraphs. Hold that thought, because the other half had neither.

## The 12B Said Yes, Because I'd Already Paid For It

The first model to cash in the unlock was the Gemma 4 12B, and its prefill went from about 1,750 tokens a second to about 2,792, sixty percent, nearly the whole raw number. I'd like to report that this was because of some smart serving choice. It was because of a bill I'd already paid. The 12B runs on the custom runtime I [built by hand](/p/the-box-you-cant-tick/) when the validated one couldn't load a model this new: plain `transformers` pinned to a dev commit, behind a small FastAPI server. It quantizes the weights on load and does its math in BF16:

```python
kwargs["quantization_config"] = BitsAndBytesConfig(
    load_in_4bit=True, bnb_4bit_quant_type="nf4",
    bnb_4bit_compute_dtype=torch.bfloat16, bnb_4bit_use_double_quant=True,
)
```

That compute dtype sends every matmul straight down the lane the mod just doubled. And because bitsandbytes quantizes at load time, there is no quantized checkpoint, no quantization format, and no offline toolchain that has to know what Gemma 4 is. The 12B never had to pass through the part of the ecosystem that hadn't caught up yet, because three months ago I'd built it a road that went around.

The two models I lean on hardest had no such road. The Gemma 4 26B and the Qwen 3.8 27B both serve on llama.cpp out of GGUF Q4 files, and I didn't even have to re-lock a node to measure them, because both are traced into pOS MLflow and the historical spans from before the unlock *are* the capped baseline. There is no span REST endpoint, so you read it straight out of postgres:

```sql
-- oc exec mlflow-postgres-0 -n mlflow -- psql -U postgres -d mlflow
-- one row per llm.call; status 'UNSET' means success, 'ERROR' means fail
select content::json->'attributes'->>'model'             as model,
       content::json->'attributes'->>'prompt_tokens'     as ptok,
       content::json->'attributes'->>'completion_tokens' as ctok,
       duration_ns
from spans
where content::json->'attributes'->>'model' = 'gemma-4-26b-a4b';
```

Take the minimum latency per token bucket so queue and concurrency noise, which only ever inflates the number, drops out, regress the lower envelope, and compare the per-token slope against a live unlocked bench. The 26B's prefill went from 3,844 to 4,386 tokens a second, about fourteen percent, and its decode inched from 131 to 139. The mod had doubled a lane, and llama.cpp's Q4 kernels were mostly driving down a different one.

So I did the obvious arithmetic, and it was the wrong arithmetic. Move the two big models from GGUF to W4A16 on vLLM, a proper quantized checkpoint running on the fast Marlin kernels, and collect the same sixty percent the 12B got. I put it in the spec that way, as if it were a checkbox. What I'd actually written down was "make every tool between these models and the fast lane understand them," for two models younger than most of those tools' latest releases.

## Every Tool Has to Catch Up Separately

A W4A16 checkpoint is not a setting. It is the output of a small supply chain: a quantizer (`llm-compressor`) that can load the model, a `transformers` underneath it that knows the architecture, a `compressed-tensors` format version it writes, and a vLLM that can read that version and route the model's layers to the fast kernels. When I built the 12B's runtime, the bleeding-edge tax looked like a one-time fee: catch one image up to one model, pin it, done. That belief is the one I want back. The tax isn't charged per model. It's charged per *tool*, and every tool in this chain had to independently learn that Gemma 4 and Qwen 3.8 exist, on its own release schedule, and they hadn't all done it in the same month.

The first wall was the same one from three months ago, almost to the word. The cluster's package mirror stops at `transformers` 4.57 and an `llm-compressor` stuck at 0.10, which is fine for every model that existed a year ago and useless for these two. So every quant job starts by building its own venv from public PyPI, on top of the image's torch:

```bash
uv venv --python /opt/app-root/bin/python --system-site-packages /tmp/venv
uv pip install --python /tmp/venv/bin/python --index-url https://pypi.org/simple \
  "compressed-tensors==0.13.0" llmcompressor protobuf sentencepiece
```

The `--python` flag is there because a bare `uv venv` grabbed a stray Python 3.9 in the image, and the newer `compressed-tensors` is written in syntax 3.9 can't parse:

```text
TypeError: unsupported operand type(s) for |: 'type' and 'NoneType'
```

The second wall taught me to stop trusting a clean `pip install`. Pinning `compressed-tensors==0.13` resolves and downloads without a single error. So does leaving it unpinned. The two land you on incompatible stacks that both *look* installed, and the first time I believed a clean resolve, it cost a serving model a downtime window: I stopped it to free its GPU for a quant job that was doomed before it started. After that, nothing touched a GPU until a no-GPU probe asserted the three facts that actually matter out loud:

```python
import transformers, compressed_tensors
from transformers.models.auto.configuration_auto import CONFIG_MAPPING_NAMES
print("transformers", transformers.__version__)
print("arch known?", "gemma4" in CONFIG_MAPPING_NAMES)      # does this stack know the model?
print("compressed_tensors", compressed_tensors.__version__)  # can my server read what it writes?
```

For both models, on a 24 GB card, against the vLLM I actually run, those three lines never came back all-green at once. Each model failed in its own way, and each way traces back to how new it is.

## Qwen 3.8 Didn't Shrink, and Then It Didn't Load

Qwen 3.8 is built on the `qwen3_5` architecture, which the mainstream `transformers` has never seen, so on 4.57 it doesn't load at all:

```text
KeyError: 'qwen3_5'
```

On `transformers` 5 it loads, but not the way any tutorial says. `AutoModelForCausalLM`, the class every quantization example on the internet uses, isn't registered for this architecture, so my quant script doesn't load the model so much as try classes until one sticks:

```python
for cls_name in ("AutoModelForImageTextToText", "AutoModelForCausalLM", "AutoModel"):
    try:
        cls = getattr(transformers, cls_name)
        model = cls.from_pretrained(SRC, torch_dtype=torch.bfloat16, low_cpu_mem_usage=True)
        break
    except Exception as e:
        print(f"[quant] {cls_name} failed: {type(e).__name__}: {str(e)[:160]}")
```

Then the quantizer, handed a calibration dataset, helpfully initialized the model's full multimodal processor, which reached for a video processor, which demanded `torchvision`, which the venv didn't have. Text-only calibration never needs a video processor. The fix is to hand it the tokenizer and keep it from guessing: `oneshot(..., processor=tok)`.

Before any of that I'd gone looking for a checkpoint somebody else had already made, because the cheapest quant is a download. The survey is its own small portrait of being early. A model this new has community quants, but they're mostly built for the people who also run things this new, which means newer cards than mine:

```text
BF16          ~52 GB    doesn't fit 24 GB
FP8           ~29 GB    doesn't fit, and needs Ada/Hopper FP8 cores (sm_89+); a 3090 is sm_86
NVFP4                   needs Blackwell (sm_100)
MLX / OpenVINO          Apple / Intel
bnb-4bit                mostly fine-tunes, not the base
```

What's left is a handful of compressed-tensors builds that keep the delta-net in higher precision, because 4-bit is known to damage it. So I made my own to see whether the risk bought anything, and it didn't shrink. Qwen 3.8 is a hybrid: Gated-DeltaNet layers interleaved with attention, a multi-token-prediction head for decode speed, and a 96K context I'd spent real time tuning. I pointed the quantizer at every `Linear` in the thing, including the delta-net projections, and told it to leave only the heads and embeddings alone:

```python
recipe = GPTQModifier(
    targets="Linear",
    scheme="W4A16",  # 4-bit, group-128
    ignore=["lm_head", "re:.*embed_tokens.*", "re:.*mtp.*", "re:.*visual.*"],
)
```

What that recipe cannot touch is the delta-net's state machinery, the `A_log`, the `dt` bias, the `conv1d`, and the small norms, none of which is a `Linear` and all of which stays in BF16 no matter what you ask of it. The result landed at 18.5 GB, tied with the community build that never quantized the delta-net at all. The INT4 projections saved about a gigabyte. The GGUF already fit everything, context and MTP head included.

I did load that community build and measured it properly, and even standing it up was a fight. It OOMed until I starved vLLM of most of what makes it fast:

```text
--enforce-eager                 # no CUDA graphs
--max-num-batched-tokens 2048   # shrink the profiling activation spike, the real OOM culprit
--kv-cache-dtype fp8
--max-num-seqs 2
```

Prefill rose, about 1,970 tokens a second against the GGUF's 1,470, a genuine thirty-four percent. But decode halved, from 59 to 32, the MTP head was gone because it wouldn't fit alongside the fat weights, and the 96K context collapsed to around 22K before the KV cache ran the card out of room. That is a trade, not an upgrade.

My own lean quant wouldn't serve at all, and it didn't die on just one thing. The quantizer, running on `transformers` 5, wrote a tokenizer class the serving image's 4.57 had never heard of:

```text
ValueError: Tokenizer class Qwen3_5Tokenizer does not exist
```

The tokenizer files themselves are ordinary Qwen BPE, so the fix is a `sed` on a JSON field, which is the moment I noticed I was hand-editing a model's identity papers to get it past a border:

```bash
sed -i 's/"Qwen3_5Tokenizer"/"Qwen2Tokenizer"/;s/"Qwen3_5TokenizerFast"/"Qwen2TokenizerFast"/' tokenizer_config.json
```

And the checkpoint itself was written in a `compressed-tensors` format one minor version newer than my vLLM reads:

```text
AttributeError: 'list' object has no attribute 'keys'
```

That is vLLM 0.18, parsing a `compressed-tensors` 0.14 quant config with the 0.13 reader it bundles, and giving up. The quantizer was new enough to read the model, and therefore new enough to write a format from the future.

## Gemma 4: The Empty Set

The 26B is the one I actually lean on, the adjudicator, well past a hundred thousand calls deep in the traces. It's the model where fourteen percent instead of sixty hurts the most, and it's where the supply chain didn't merely fail to line up. It tightened into a flat contradiction.

It opened with a joke at my expense. Gemma 4's tokenizer config was written by a development build of `transformers`, which stored `extra_special_tokens` as a list. The released `transformers` 5 expects a dict, and says so like this:

```text
AttributeError: 'list' object has no attribute 'keys'
```

Same sentence as the Qwen failure, word for word, from a completely different cause. When two unrelated layers of the stack throw the identical error for unrelated reasons, the error message has stopped being information. The fix was to override the field on load, `AutoTokenizer.from_pretrained(SRC, extra_special_tokens={})`, and to start reading tracebacks a lot further up.

The recipe itself is where Gemma's architecture shows. It's a 128-expert mixture-of-experts, and the one thing you must not quantize is the router that picks the experts, because 4-bit routing weights wreck expert selection:

```python
recipe = GPTQModifier(
    targets="Linear",
    scheme="W4A16",
    ignore=["lm_head", "re:.*embed_tokens.*", "re:.*vision_tower.*", "re:.*\\.router\\..*"],
)
```

None of that mattered, because the job couldn't produce a servable checkpoint at any setting. Only `transformers` 5 knows what Gemma 4 is. The `llm-compressor` that runs on `transformers` 5 writes `compressed-tensors` 0.14. My vLLM reads 0.13. So I pinned `compressed-tensors` back to 0.13 to match the server, and the resolver, satisfying that pin, quietly walked `llm-compressor` back to a release whose dependencies cap `transformers` at 4.57:

```text
ValueError: The checkpoint you are trying to load has model type `gemma4`
but Transformers does not recognize this architecture.
```

Laid out flat, the whole knot is two lines:

```text
llm-compressor on transformers 5   ->  reads gemma4            ->  writes ct 0.14  ->  vLLM 0.18 (ct 0.13) can't load it
llm-compressor pinned to ct 0.13   ->  drags transformers 4.57  ->  can't read gemma4
```

The tool that can read the model writes a format my server can't load. The tool that writes the format my server loads can't read the model. No single piece is broken. Each is correct for its own month, and Gemma 4 is newer than the month in which they'd all agree. I ran the quant job four times, tightening the pins between each run, before I accepted that the empty set was the honest answer and stopped.

## A Fourth Kind of Fit

I've spent a few posts in this series taking the word ["fits"](/p/your-model-fits-your-context-doesnt/) apart, because it hides more decisions than any other word in this work. A model fits in VRAM. Its context fits, or doesn't, once the application is done stuffing the window. Its real concurrent workload fits, or falls over at the tenth caller. Three different questions wearing one word.

This is a fourth, and the name I keep landing on is **calendar fit**. Is your model old enough that every tool between it and the hardware has already learned it exists? Weight fit is measured in gigabytes and context fit in tokens. Calendar fit is measured in weeks, and you fail it by running anything good the month it comes out. The card can now do twice the tensor-core throughput, that capability is sitting right there, and for two of my three models I cannot route a single matmul through it, because the chain of libraries that would do the routing hasn't all caught up to the same date. The 12B passed only because I'd already dragged its one tool forward by hand. Calendar fit is the one kind of fit that fixes itself if you do nothing, which is exactly what makes it so tempting to fight.

## Where It Actually Landed

Stated plainly, so I can't soften it later. The OpenShift half is done and durable: three GeForce cards unlocked at boot by a stock Red Hat operator, before the stock NVIDIA driver loads, surviving reboots, with the whole recipe in four files and one rebuild owed per kernel change. If you run GPUs on OpenShift, that's the part of this post worth taking, and the Longhorn drain fix is worth taking even if you never touch a GPU. The mod keeps its one clean model win: the 12B is about sixty percent faster at prefill, and that stays. The two big models stay on llama.cpp and GGUF, exactly where they already were, collecting the fourteen and six percent the mod hands a runtime that mostly isn't using the doubled lane. llama.cpp, the engine I keep half-apologizing for, is the only thing on this cluster that fits the weights, the context, and the extra heads on 24 GB and serves a quant format it can actually read. It passes calendar fit because it had already shipped support for both architectures and nothing else in my chain had, not because I chose it wisely.

Three months ago I ended a post by saying that the day I updated that pinned dev build, I'd be back in the same scavenger hunt, and I called it a standing bill I'd agreed to keep paying for the privilege of being early. I didn't expect the bill to be itemized by tool. There is a path to the full number: rebuild the serving image on a stack where a Gemma-4-aware `transformers`, a vLLM that reads `compressed-tensors` 0.14, and the quantizer all agree, then find out whether Gemma 4's mixture-of-experts even routes through the fast W4A16 kernels once it loads. That is real surgery on the image that serves production, to buy early what the mainstream will very likely hand me for free in a few weeks. I haven't decided it's worth it, and writing that down is the first time I've let myself not decide.

The card can go twice as fast now. Two of my three models are too new to ask.
