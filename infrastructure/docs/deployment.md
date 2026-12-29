# Deployment and verification

**M** = on your Mac, in the top folder of the repository. **E** = on the EC2 instance, after `./infra connect`.

## Permissions

`provision` uses your own permissions, as CloudFormation acts for you. An administrator has all of them. For a restricted user or role, this policy is a starting point. It was
written from memory and not tested. Replace `<account>`.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "Stack", "Effect": "Allow", "Action": [
      "cloudformation:CreateChangeSet", "cloudformation:DescribeChangeSet", "cloudformation:ExecuteChangeSet", "cloudformation:DeleteChangeSet",
      "cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents", "cloudformation:ListStackResources", "cloudformation:GetTemplate",
      "cloudformation:UpdateTerminationProtection", "cloudformation:DeleteStack", "cloudformation:TagResource"],
      "Resource": "arn:aws:cloudformation:us-east-2:<account>:stack/archival-mvp/*"},
    {"Sid": "ComputeAndNetwork", "Effect": "Allow", "Action": [
      "ec2:Describe*", "ec2:CreateTags", "ec2:RunInstances", "ec2:StartInstances", "ec2:StopInstances", "ec2:TerminateInstances", "ec2:ModifyInstanceAttribute",
      "ec2:AssociateIamInstanceProfile", "ec2:CreateVolume", "ec2:AttachVolume", "ec2:DetachVolume", "ec2:ModifyVolume", "ec2:DeleteVolume",
      "ec2:CreateVpc", "ec2:ModifyVpcAttribute", "ec2:DeleteVpc", "ec2:CreateSubnet", "ec2:ModifySubnetAttribute", "ec2:DeleteSubnet",
      "ec2:CreateInternetGateway", "ec2:AttachInternetGateway", "ec2:DetachInternetGateway", "ec2:DeleteInternetGateway",
      "ec2:CreateRouteTable", "ec2:CreateRoute", "ec2:AssociateRouteTable", "ec2:DisassociateRouteTable", "ec2:DeleteRoute", "ec2:DeleteRouteTable",
      "ec2:CreateSecurityGroup", "ec2:AuthorizeSecurityGroupEgress", "ec2:RevokeSecurityGroupEgress", "ec2:DeleteSecurityGroup"],
      "Resource": "*", "Condition": {"StringEquals": {"aws:RequestedRegion": "us-east-2"}}},
    {"Sid": "InstanceRole", "Effect": "Allow", "Action": [
      "iam:CreateRole", "iam:GetRole", "iam:DeleteRole", "iam:TagRole", "iam:PutRolePolicy", "iam:GetRolePolicy", "iam:DeleteRolePolicy",
      "iam:CreateInstanceProfile", "iam:GetInstanceProfile", "iam:DeleteInstanceProfile", "iam:AddRoleToInstanceProfile", "iam:RemoveRoleFromInstanceProfile"],
      "Resource": ["arn:aws:iam::<account>:role/archival-mvp-*", "arn:aws:iam::<account>:instance-profile/archival-mvp-*"]},
    {"Sid": "GiveTheRoleToEC2", "Effect": "Allow", "Action": "iam:PassRole", "Resource": "arn:aws:iam::<account>:role/archival-mvp-*",
      "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}},
    {"Sid": "Manage", "Effect": "Allow", "Action": [
      "ssm:SendCommand", "ssm:GetCommandInvocation", "ssm:StartSession", "ssm:TerminateSession", "ssm:ResumeSession", "ssm:DescribeInstanceInformation", "ssm:GetParameters"],
      "Resource": "*"},
    {"Sid": "Look", "Effect": "Allow", "Action": [
      "sts:GetCallerIdentity", "cloudformation:ListStacks", "servicequotas:GetServiceQuota", "freetier:GetAccountPlanState", "ce:GetCostAndUsage"],
      "Resource": "*"}
  ]
}
```

`iam:CreateRole` with `iam:PutRolePolicy` lets its holder create a role with any permission, even if only under this name. Keep such a user as safe as an administrator.

**If the account refuses to create or pass the role,** CloudFormation says so and rolls back. There is no workaround: without a role, Systems Manager cannot reach the instance, and the
alternatives would be an open port or stored credentials. Ask whoever manages the account to allow the `InstanceRole` and `GiveTheRoleToEC2` statements, or use an account that has them.

## Part 1: Set up

1. **M** Check the image versions in [`images/pins.conf`](../../images/README.md). Review and commit `images/`, `infra` and `infrastructure/`. Run `./infra validate`, then `python3 -m unittest infrastructure.tests.test_commands`.
2. **M** Create `infrastructure/config/local.env` from the example. Compare the prices in `defaults.env` with the AWS price list.
3. **M** `aws login --profile archival`, set `ACCOUNT_ID`, then `./infra preflight`. Resolve every `FAIL`, and read every `WARN`.
4. **M** `./infra plan`. Optional: `./infra plan --change-set` lets CloudFormation check it, without creating a resource.
5. **M** `./infra provision`. It shows account, region, resources and costs, and asks before the change set and again before **charges begin**. It then reports four separate states: instance running,
   status checks passed, Systems Manager connected, setup completed. If it is interrupted, run it again: it continues, and creates nothing twice.
6. **M** `./infra status`. Note the time of the automatic stop.
7. **M** `./infra deploy <project>`, then `./infra test <project>`.

## Part 2: Verify the instance

Use no key and no real source until this is done. `[auto]` items are part of `./infra verify <project>`, which needs `./infra up <project>` first. Do the others by hand.

Police only, before `up`: **E** `sudo archival edit police env`, and set `POLICE_ARCHIVE_LIVE=I-AM-AUTHORIZED-TO-COLLECT`. Its gateway refuses to start without it. The
attestation and `archival authorize` still block every collection.

**Network**

- [ ] `[auto]` Nothing on the host listens to the network, and no container publishes a port
- [ ] **M** No inbound rule. The output must be `[]`:
  ```sh
  aws ec2 describe-security-groups --profile archival --region us-east-2 --filters Name=tag:ManagedBy,Values=archive-monorepo-infrastructure --query 'SecurityGroups[].IpPermissions[]'
  ```
- [ ] `[auto]` Containers reach neither the metadata service nor private addresses nor the host. Those without a way out do not reach the internet either
- [ ] **E** The firewall counts what it drops. After `verify`, the counters in the forward and input chains are above zero: `sudo nft list table inet archival_guard`
- [ ] **E** Containers without Python are not probed. For curriculum, the proxy must refuse private addresses: `sudo archival compose curriculum -- run --rm agent check`

**Access**

- [ ] **M** `./infra connect` opens a terminal, and `./infra status` shows `Systems Manager: Online`
- [ ] **E** `[auto]` The metadata service refuses requests without a token
- [ ] **E** SSH is off: `systemctl is-enabled ssh.service ssh.socket` prints `masked` twice

**Credentials**

- [ ] **E** The host has none of yours: `sudo ls -a /root /home` shows no `.aws`, `.ssh/id_*`, `.codex` or `.claude`
- [ ] **E** Each key file has its container's user as owner and mode 0400: `sudo ls -ln /etc/archival/*/secrets`
- [ ] **E** Converter, browser, processor and gateway have no `/run/secrets`: `sudo docker exec <container> ls /run/secrets` fails

**Containers and documents**

- [ ] `[auto]` No privileges, capabilities or root users, read-only file systems, memory limits
- [ ] **E** The parser has no network. For police this prints only `lo`: `sudo archival compose police -- exec processor python -c 'import socket; print(socket.if_nameindex())'`
- [ ] **E** Everything else in the project's own guide: [curriculum, step 5](../../curriculum-archival/docs/DEPLOYMENT.md#5-verify-the-security-controls-by-hand), [police, step 4](../../police-archival/docs/deployment.md#4-verify-isolation).
      Write `sudo archival compose <project> --` where they say `docker compose`. Some of those steps contact `example.com` or `nip.io`. For police, then confirm each item with `sudo archival edit police attestation`

**Storage**

- [ ] **E** Put a file on the volume: `echo test | sudo tee /srv/archival/verification`. **M** `./infra stop`, `./infra start`. **E** The file is there. Remove it
- [ ] **M** `./infra bootstrap` again says that the volume is already mounted, and the archive is unchanged
- [ ] **M** Optional, while the archive is still empty: `./infra destroy`, then provision with the kept volume. This proves the recovery path before it matters

**Automatic stop**

- [ ] **M** Set `MAX_RUNTIME_MINUTES=30` and `STOP_GRACE_MINUTES=5`, run `./infra stop`, `start` and `bootstrap`, and close every session. After 30 minutes, `./infra status` shows `stopped`, not `terminated`. Set the values back, and run `bootstrap` again
- [ ] **M** `./infra extend 30m` changes `./infra runtime`, and after a new start the normal limit is back
- [ ] **E** Start a short collection with `--then-stop`. About 6 minutes after it ends, `./infra status` on your Mac shows `stopped`

**Resources and cost**

- [ ] **E** `sudo docker stats` and `free -m` during `archival test` and `up`: memory stays below the limits, and nothing is killed
- [ ] **M** `./infra costs` lists one instance, two volumes, no Elastic IP and no snapshot. Look again after a day, with `--billed`

## Part 3: First real collection

This is a separate decision. When every item above passes for the deployed commit:

1. **E** Set the model with `sudo archival edit <project> env`, and the key with `sudo archival set-secret`.
2. **E** `sudo archival down <project>`, `up <project>` (police: with `--profile <provider>-api`), and `verify <project>` again, now with the model's container.
3. **E** `sudo archival authorize <project>`.
4. **E** One school or one department, with small limits, as the project's guide describes. Watch `sudo docker stats`.
5. Compare the result with the website before you go on.
