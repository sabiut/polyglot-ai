# AWS

Open **View → AWS** (`Ctrl+Shift+W`) to browse your AWS resources. You can investigate an incident, open an EC2 session or inspect a database without starting a chat. Your AWS profile determines which resources you can access. Your [chat provider](Chat#providers-and-models) determines which model receives information you share.

## Connect your account

1. Install the [AWS CLI](https://aws.amazon.com/cli/) and configure a profile. For an existing SSO profile, refresh its session in a terminal with `aws sso login --profile work`. Replace `work` with your own profile name.
2. Check the identity in the terminal with `aws sts get-caller-identity --profile work`. Compare the account ID and caller with the identity shown under the panel selectors.
3. Choose your **profile** and **region**. Start with a read-only role if you only need to inspect resources. When a refresh detects a different account, the panel clears the previous account's rows and details.
4. Select a resource. Read its summary, then expand your investigation with the full output or right-click actions. Check the account and region again before approving a change.

Polyglot reads profile names from the AWS configuration and shared credentials files and looks up the configured region. The AWS CLI handles authentication. You don't need to paste AWS credentials into Chat or **Settings → Accounts**.

## Investigate a failing service

| Question | Where to look |
| --- | --- |
| What started failing? | Open a firing **CloudWatch alarm** and read the reason for its state. |
| Is a deployment involved? | Right-click the **ECS service** and compare **Recent events** with **Running tasks**. |
| Where is a request failing? | Select the **load balancer**, follow its listener to a **target group**, then compare the health check path, port and failed target reasons. |
| What did a Lambda function log? | Select the function and right-click **Tail logs (last hour)**. This reads logs without invoking the function. |

To get a second opinion, check the title of the details pane and choose **Send details to AI**. Review the draft and remove any sensitive business data before sending. Try *“Group these errors by cause. Quote the log lines that support each conclusion. Use only the text I supplied.”*

## What it shows

The region defaults to the profile’s configured region when available. You can type a region outside the list. If the format is invalid, the field returns to the active region. The panel loads these 17 resource types in parallel.

| Group | Resources | Shown in the list |
|---|---|---|
| Compute | **EC2** instances | Name, state (coloured), type, IP |
| | **Lambda** functions | runtime, last modified |
| | **ECS services** | cluster / service, running/desired tasks |
| | **EKS clusters** | status, Kubernetes version |
| | **ECR repositories** *(from 0.18.31)* | how many images, the latest one's tags and push date |
| Data | **S3 buckets** | the bucket's region, creation date (all regions are listed) |
| | **RDS databases** | status (coloured), engine and class |
| | **DynamoDB tables** | status, item count |
| Networking | **VPCs** | state, IP range (the default VPC is marked and listed last) |
| | **Subnets** | **public** or **private**, IP range, availability zone, VPC |
| | **Load balancers** | state (coloured), type, internet-facing or internal |
| | **Target groups** | healthy targets out of the total (coloured), protocol and port, the load balancer in front |
| | **Security groups** | what is open to the whole internet, rule counts, VPC |
| Messaging | **SQS queues** | messages waiting and in flight |
| | **SNS topics** | confirmed subscribers |
| Operations | **CloudFormation stacks** | status (failures and rollbacks in red), last update |
| | **CloudWatch alarms** | state — firing alarms listed first |

Sections with nothing in them fold into one *None here: …* line, so the
list only shows what you have. Click a section's ▾ / ▸ header to collapse
or expand it; collapsed sections stay collapsed across refreshes. Type in
**Filter resources…** to narrow every section at once.

Each service appears as soon as it has answered *(from 0.18.36)* — a slow
or throttled one holds up only itself, and the list says how many are
still loading. You can open a resource while the rest arrives.

**Large accounts.** Some listings show 200 resources at a time. A heading such as *EC2 (200+)* means more are available. Once the refresh finishes, choose **Load more…** (from 0.18.36). The filter searches loaded pages. It stays active when you fetch another page, even if the first page had no matches. The panel merges and sorts results, keeping firing alarms first. **Refresh** returns to the first page.

ECS has separate limits of 20 clusters and 100 services per cluster. For EKS, ECR, DynamoDB, SQS, SNS and target groups, the panel limits extra status and count lookups to the first twelve rows per fetch.

The account ID and caller identity appear under the selectors. Each
section fails independently: if a profile lacks permission for one
service you see a hint under that section, naming the action that was
refused, and the rest still loads. Switching profile or region clears
the list and the details at once, so nothing on screen belongs to the
previous account.

**Select a resource** to see its summary and full CLI output in the details pane. For example, an EC2 summary shows the state, addresses, VPC and security groups. A Lambda summary shows environment variable names, while the full local output can include their values. Use the header buttons to open a larger window, visit the **AWS Console** or prepare a chat draft.

Use **Refresh** for a fresh listing. Some actions also trigger a follow-up refresh. The panel does not continuously poll AWS.

### ECR repositories *(from 0.18.31)*

The private repositories in the selected region. The list shows how many
images each holds and the latest one — its tags and the day it was
pushed, plus its scan result when that includes **critical** findings.
A repository's details show:

- its **URI** (what you `docker push` and `docker pull`), whether tags
  are mutable, scan-on-push and encryption;
- the **ten newest images** — tags, when pushed, size, and what the scan
  found (`2 critical, 5 high, 12 lower`), with untagged images shown by
  the start of their digest;
- the **lifecycle policy** in words (`untagged images: expire 14 days
  after they were pushed`), or that there is none and images are kept
  until someone deletes them;
- the **access policy** in words — who else may use the repository and
  for what (`account 444455556666 can pull`). A statement that lets in
  everyone reads `ANYONE can pull`.

Only read calls are made — `ecr describe-repositories`,
`describe-images`, `get-lifecycle-policy` and `get-repository-policy` —
and one request reads up to 1,000 of a repository's images; past that
the details say the newest may not be among those shown. Right-click a
repository for **Copy repository URI** and **Copy docker login command**
— the `aws ecr get-login-password … | docker login …` line for its
registry, with your profile and region filled in. Copying it runs
nothing and it contains no password. Public (ECR Public) repositories
are not listed.

### Networking *(from 0.18.28)*

The five Networking sections only read — `ec2 describe-…` and
`elbv2 describe-…` calls — and their details answer the questions you
would otherwise click through several console pages for:

- **VPC** — its IP ranges, internet gateway and NAT gateways, then every
  subnet with its range, zone and whether it is public or private.
- **Subnet** — free addresses, the route table it uses and each route in
  it, and what that makes it: *public* (it routes to an internet
  gateway), *private, out through a NAT gateway only*, or *private with
  no route to the internet*. A route whose target has been deleted is
  marked as a blackhole. Public or private comes from the route table —
  not from the "auto-assign public IP" switch, which is shown separately.
- **Load balancer** — DNS name, zones and security groups, then each
  listener and where it sends traffic (`HTTPS:443 → api`,
  `HTTP:80 → redirect to HTTPS:443`), and each target group behind it
  with its health. Application, network and gateway load balancers are
  listed; Classic ones are not. Right-click for *Copy DNS name*.
- **Target group** — protocol and port, the health check (path, port,
  interval, expected codes, thresholds), then every target with its
  state, unhealthy ones first with AWS's reason
  (*Health checks failed with these codes: [502]*).
- **Security group** — what it lets in *from anywhere*, every inbound and
  outbound rule on a line of its own (`tcp 1433  from sg-0abc  — from the
  bastion`), and what uses it (instance IDs, or what AWS wrote on the
  network interface, such as `RDSNetworkInterface`).

In the list, a security group's status shows the ports open to
`0.0.0.0/0` or `::/0` — `open: 80, 443`, or `open: everything`. It is
coloured when that goes beyond a web server's ports 80 and 443, so an
SSH or database port the whole internet can reach stands out.

## Actions (right-click)

Depending on the resource, the menu offers **Open in AWS Console**, **Copy ID / ARN / URL** and **Send details to AI**. The Console opens in your browser, so check its active account separately. **Send details to AI** uses the currently displayed details pane.

- **Lambda** — *Tail logs (last hour)* from CloudWatch, *Configuration*,
  *Invoke…* with a JSON payload (asks for confirmation)
- **EC2** — *Describe*; *Connect via SSH…* (opens the SSH dialog
  pre-filled with the instance address) and *Connect via Session
  Manager (SSM)* (runs `aws ssm start-session` in the terminal — no
  open port 22 needed) for a running instance; *Stop* / *Reboot* a
  running instance or *Start* a stopped one (each asks for confirmation)
- **ECS** — *Describe*, *Recent events*, *Running tasks*, *Force new
  deployment…*
- **EKS** — *Describe*, *Node groups*, *Add to kubeconfig…* (runs
  `aws eks update-kubeconfig`, after asking, so the Kubernetes panel can
  browse the cluster)
- **ECR** — *Describe*, *Copy repository URI*, *Copy docker login command*
- **S3** — *List top-level objects*, *Copy s3:// URI*
- **RDS** — *Describe*, *Connect in Database panel…* (opens the
  [Database panel](Database#connecting-to-an-rds-database-from-the-aws-panel)'s
  connection dialog with the endpoint, engine and user filled in, and a
  Session Manager route if the database is private); *Snapshots* (lists
  the manual and automated snapshots that exist); *Create snapshot…*
  (from 0.18.22 — see below)

**Create snapshot…** takes a manual RDS snapshot: AWS's own complete,
restorable copy of the instance. It asks for a name (suggesting
`<instance>-manual-<date>-<time>`), checks it against RDS's naming
rules, then shows a confirmation with the profile, region and the exact
`aws rds create-db-snapshot …` command before running anything. For an
Aurora instance, or a member of a Multi-AZ DB cluster, the snapshot is
taken of the **cluster** (`create-db-cluster-snapshot`), because RDS
doesn't snapshot those instance by instance — the confirmation says so.
A manual snapshot is kept, and billed as backup storage, until you
delete it; on a Single-AZ instance, reads and writes can pause for a
moment while it starts. Restoring a snapshot creates a *new* instance
and is done from the AWS console or CLI. To get the data as a file
instead, use [Back up in the Database panel](Database#backing-up-and-restoring-from-01822).

Confirmations show the **account ID and user or role** once the account has loaded (from 0.18.36). Review the resource, profile and region before accepting. **Add to kubeconfig…** also changes your local Kubernetes context.

**Send details to AI** puts the details pane into the chat with a prompt
to explain it and suggest next steps — the fastest route from "this
Lambda is failing" to a fix. It only fills in the message; nothing is
sent until you send it.

## What is withheld from the AI

The local **Full output** can contain secrets. Polyglot applies an AWS filter to the chat draft, the AI's view of the details pane and results from the AWS tools. Recognized sensitive values are replaced with `[REDACTED]`.

- **environment variable values** of Lambda functions, ECS and Batch
  containers, CodeBuild projects, App Runner, Amplify and Elastic
  Beanstalk, and API Gateway stage variables. All of them, not only the
  ones that look secret: a value has no shape to recognise it by. The
  names stay, so the assistant can still tell you which are set;
- `Authorization`, cookie and API-key **headers**, bearer tokens and the
  signature in pre-signed URLs — in a Lambda response, a log line or
  anywhere else;
- CloudFormation **outputs, parameters and exports**, SSM parameters and
  tags whose name says they are secret (`DbPassword`, `ApiToken`), every
  `SecureString` parameter, and any field named for one (`SecretString`,
  `ClientSecret`, `SessionToken`);
- **credentials in logs** (`password=…`, `"client_secret": "…"`) and in
  **connection strings** (`postgres://user:…@host`, `Password=…;`,
  `redis://:…@host`);
- private keys, to their end.

For services such as Lambda and CloudFormation, the AI may receive
`[REDACTED]` for an entire response if a query, text format or shell
pipeline removes the fields needed to identify sensitive values. Request
the full JSON without a projection to retain the most context.

Identifiers are kept — ARNs, IDs, names, `NextToken` — because the
assistant needs them to be useful. When something was withheld it is
told so, so it reports a gap as a gap. This is a filter for the common
places, not a guarantee: a secret you put in a resource *name* or a
description is not recognised.

## The AI can use AWS too

Choose a model marked **Tools**. For a live check, ask *“Using the selected AWS profile and region, list firing CloudWatch alarms. Describe only the affected resources and make no changes.”* The assistant can request AWS data independently of the details pane.

- `aws_cli` — runs any AWS CLI command. **Read-only calls**
  (`describe-*`, `list-*`, `get-*`, `s3 ls`, `logs tail`, …) run
  immediately. Anything that changes state shows an approval card with
  the exact command first; destructive verbs (`terminate`, `delete`,
  `s3 rm`, bucket-policy changes, …) get an amber warning.
- `aws_logs_tail` — fetches recent CloudWatch Logs from a log group,
  optionally filtered (e.g. `ERROR`).

The tools use the **profile and region selected in the AWS panel** when the tool request omits them. An explicit profile or region takes precedence. If an approval card is open, changing the panel selection does not retarget that request. Reject it and request a new command if the target is wrong.
Their results pass through the filter described under
[What is withheld from the AI](#what-is-withheld-from-the-ai),
as does an `aws` command the assistant runs in the shell.

Some calls that look like reads still ask first, because of what they
return or touch:

- stored data — `query`, `scan`, `select` and fetching an item, record
  or result;
- credentials and secrets — tokens, passwords, API keys, pre-signed
  links, instance user data;
- anything with a `file://` or `fileb://` argument, or that writes its
  result to a local file.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| No profiles or an expired session | Check `aws configure list-profiles` and renew the selected SSO session. Verify that the app can find `aws` on its PATH. |
| One section says AccessDenied | Inspect the action named in that section. Other services can still load. Check the active role's permissions for that action. |
| A resource seems missing | Check the account, region and filter. Use **Load more…** for paginated results. ECS has separate limits. |
| Chat sees only `[REDACTED]` | Request structured JSON without `--query` or shell filters. Sensitive values remain masked. |
| A private RDS endpoint is unreachable | See [RDS connections and tunnels](Database#connecting-to-an-rds-database-from-the-aws-panel). |
