# Sandbox security: to do

Open questions and ideas that follow on from [docker-sandbox-security.md](docker-sandbox-security.md).

- **Risks by style of sandbox use.** We should think about how the risks differ between the ways Inspect uses a sandbox:
  - The "classic" case: the agent loop runs in Inspect, which makes `exec`, `read_file` and `write_file` calls into the sandbox.
  - Inspect injects `inspect-sandbox-tools` into the sandbox, makes RPCs to it and streams data back.
  - The agent loop itself runs in the sandbox, e.g. Claude Code via the agent bridge. Inspect is much more hands-off here and only sees model calls.
- **bubblewrap to shield Inspect's own files.** Could bubblewrap be used inside containers to shield our files and directories from the agent, e.g. what we inject and the locations we read from and write to in support of `inspect-sandbox-tools`?
- **bubblewrap and Docker defaults.** As noted in the design doc, bubblewrap doesn't work with Docker's out-of-the-box configuration, apparently because of seccomp. Is that profile enabled or disabled by default? Should we change the default for our evals? Are there other defaults we should change to secure containers better?
- **nsjail.** nsjail may be a similar product to bubblewrap. Does it have the same limitations?
- **bubblewrap network restrictions.** bubblewrap may be able to restrict network access, but how easily could an agent circumvent that? For example, it could write a file, edit its crontab, wait, then read the result on its next call.
- **A secure sandbox that doesn't run on a laptop.** We started this exercise aiming to improve the situation for near-hobbyist users. We might instead decide to spend effort on a secure sandbox that doesn't run on a laptop, e.g. using AWS Nitro Sandboxes, and tell users that running evals on a laptop is unsafe and they should use this instead, which requires paid infrastructure. [AWS Nitro Sandboxes](https://aws.amazon.com/about-aws/whats-new/2026/11/nitro-sandboxes-eks-ecs-ec2/) (launched November 2026) give each EKS pod, ECS task or EC2 workload its own Nitro Hypervisor VM, at no charge beyond the instances. On EKS this is a [Kubernetes RuntimeClass](https://aws.amazon.com/blogs/containers/aws-nitro-sandboxes-hardware-enforced-workload-isolation-on-amazon-eks/), so it might work with the k8s sandbox with little change.
