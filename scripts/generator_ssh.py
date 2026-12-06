"""OpenSSH transport options for isolated k6 generators."""


def ssh_base_args(remote):
    args = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if remote.get("ssh_port"):
        args.extend(["-p", str(remote["ssh_port"])])
    if remote.get("ssh_key"):
        args.extend(["-i", str(remote["ssh_key"])])
    return args


def scp_base_args(remote):
    args = ["scp", "-q", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if remote.get("ssh_port"):
        args.extend(["-P", str(remote["ssh_port"])])
    if remote.get("ssh_key"):
        args.extend(["-i", str(remote["ssh_key"])])
    return args
