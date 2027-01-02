# AWS

Open **View → AWS** (`Ctrl+Shift+W`) to browse your AWS resources. You can investigate an incident, open an EC2 session or inspect a database without starting a chat. Your AWS profile determines which resources you can access. Your [chat provider](Chat#providers-and-models) determines which model receives information you share.

## Connect your account

Install the [AWS CLI](https://aws.amazon.com/cli/) and open **View → AWS**. If you already have a profile, choose its **Profile** and **Region**. Otherwise, **Connect to AWS** offers three ways to get started. You can also open **Connection → Add AWS account** at any time. This creates a local CLI profile for an existing AWS account.

| Choose | When to use it | Command for a profile named `work` |
| --- | --- | --- |
| **Sign in with AWS Console** | You use the AWS Management Console. [Browser sign-in](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html) needs AWS CLI 2.32.0 or later and permission to sign in for local development. | `aws login --profile work` |
| **Set up AWS SSO** | Your organisation uses [IAM Identity Center](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sso.html). Use CLI v2 and have your SSO start URL and SSO region ready. Follow the browser prompt and select your account and role. | `aws configure sso --profile work` |
| **Configure access keys** | You have an access key ID and secret key. [AWS configure](https://docs.aws.amazon.com/cli/latest/reference/configure/index.html) saves keys locally. Keep the terminal private while entering them. | `aws configure --profile work` |

1. Choose a profile name such as `work` or `team-dev`. Use a separate name for each account or sign-in method. The panel checks the installed CLI version and explains when a method needs a newer version.
2. Review the command and choose **Open terminal**. Finish any Session Manager work first. Starting setup closes existing AWS sessions in the panel. Changing an existing profile requires confirmation and can affect other tools that use it.
3. Follow the AWS prompts in the dedicated terminal on Linux or macOS, or in a separate Windows console. The AWS CLI handles credentials. The panel receives the exit outcome and keeps the terminal transcript out of chat, the AI panel reader and diagnostics. Never send keys or browser codes to the assistant.
4. After a successful exit, Polyglot looks up that exact profile, checks the caller with AWS STS and loads the resources. If the profile is missing, setup stops. The region comes from `AWS_REGION`, then `AWS_DEFAULT_REGION`, then the configured profile, with `us-east-1` as the fallback.
5. Check the account ID, user or role and region under the selectors before acting. Start with a read-only role if you only need to inspect resources. The update time shows when the listing last finished, in local time.

**Connection → Manage profiles** lets you select an existing profile and see its region. **Use this profile** verifies it without changing its settings. Select a setup method to update it. For an existing SSO profile, use **Connection → Sign in with AWS SSO** to renew the session without configuring it again.

Polyglot checks both AWS files before offering to replace a profile. Names in the config file can use tabs, spaces or quotes, as in `[profile "team dev"]`. The credentials file uses literal names such as `[team dev]`. If you use `AWS_CONFIG_FILE` or `AWS_SHARED_CREDENTIALS_FILE`, the panel expands environment variables and passes the same absolute paths to the setup terminal. Relative paths start in Polyglot’s working directory. Chat uses the same files even when it runs a read in a temporary directory. If either file is unreadable, resolve the error before trying setup again.

The panel checks the profile again just before launching setup. A change to the account, source role or sign-in settings can invalidate an open dialog. Close it, choose **Reload profiles**, and check the selected profile before signing in again. When renewing a Console session, Polyglot checks the selected profile, every intermediate role and the Console source again after the terminal exits. An unchanged destination reconnects in the selected region. If the destination changes or the files become unreadable, automatic reconnection stops. SSO also checks for changed sign-in settings before reconnecting.

**Changing sign-in methods?** Create a separate profile. The CLI can keep an older credential source active after saving new keys. Polyglot blocks incompatible updates, including writing access keys over an SSO profile, a role, a temporary session or an external credential process. It leaves the original settings in place.

**Cancel setup**, closing the terminal, switching profile or region, or quitting stops the local setup command. The CLI may already have saved settings and a browser tab may remain open. After cancellation or a failed setup, choose **Reload profiles** to check what was saved before trying again. If you configured credentials outside the panel, **Test connection** checks the current selection.

## Verify the connection

**Connection → Test connection** clears the listing and checks the identity with AWS STS alone. Choose **Load resources** when you are ready to query services. The panel requires a 12-digit account ID and a caller ARN for that same account. A successful identity check does not guarantee access to each service.

When you open the panel, refresh resources or choose **Test connection**, the initial identity check has a 15-second countdown. If the check times out, Polyglot stops that attempt and shows **Automatic retry** with one more 15-second countdown. The retry uses the same profile, region and operation. A connection test still checks only your identity. A refresh starts listing resources only after identity verification succeeds.

Choose **Cancel** during either attempt to stop checking. Switching profiles or regions also stops the previous check. A late reply cannot replace your new selection. After two timeouts you can start a new check manually.

An explicit timeout from the AWS CLI uses the same retry allowance as the countdown. Short retry delays for other transient errors count toward the current attempt. Credential errors, permission denials and completed checks awaiting display do not trigger another attempt. The countdown ends when the identity is verified. It does not restart browser sign-in, Session Manager, resource changes or later service checks.

If you cancel a refresh or it times out, the panel keeps the last verified listing and open sessions only while that caller remains valid. The status line tells you when you are seeing prior results. Use **Refresh** to try again.

On a full refresh, the panel checks the caller before listing services in parallel. It groups completed services into batches and checks the account and caller again before showing each batch. Until that check passes, the new rows stay out of the tree, search results and AI panel reader. A slow service can finish in a later batch.

If a batch check detects a different caller or expired credentials, the panel clears the previous account’s details and closes its Session Manager terminals without waiting for slower services. The panel stops the local discovery commands for that refresh and discards any late results. Starting another refresh also stops the previous discovery run.

The panel checks the caller before and after reading details, logs or another page of resources. If a check finds a different caller or a service reports expired credentials during the read, the panel discards the result. Even if the original account is back by the time a log request finishes, you need to request the logs again.

When checks overlap, the panel uses the order in which the requests started. A newer, independent check can restore the connection. A delayed failure still invalidates earlier pending changes and session launches, even when it arrives after that successful check.

If you see **Caller check superseded**, refresh the listing or repeat the affected read. For a resource change, check its status in AWS before deciding whether to repeat it.

**Connection → Reload profiles** picks up your first externally configured profile and its region. The initial `default` and `us-east-1` placeholders do not override it. After you connect, reloading keeps your selected profile and region if available. If your selected profile disappeared, choose a replacement yourself. Changing profiles or regions clears the previous details immediately. Results that arrive late cannot replace the current selection.

## Recover a connection

If AWS cannot verify your identity, the panel shows recovery steps in place of the resource list. Credentials stay with your AWS CLI. Never paste access keys, session tokens or browser codes into chat.

| What you see | What to do |
| --- | --- |
| Connection timed out | Both attempts timed out. Check the selected region and network. Choose **Retry connection test** to check identity alone, or **Retry and load resources** for a full refresh. A timeout alone cannot identify a VPN problem or establish that your credentials expired. |
| Connection check stalled or failed locally | The local check could not start in time or encountered an application error. Retry, then restart Polyglot if it persists. Check the application log for details. |
| Could not display the connection result | The CLI finished but Polyglot could not show the result in time. Retry the check. A completed CLI process alone does not verify the account. |
| Cannot resolve the AWS address | Check DNS and the selected region. |
| Cannot reach the configured proxy | Check the proxy settings inherited by the AWS CLI. |
| AWS certificate check failed | Check the system clock and the certificate authority configured for the AWS CLI. |
| Authentication failed (`InvalidClientTokenId`) | Check the selected profile. Choose **Switch profile** if you have another one. Refresh the credentials through your usual provider, then choose **Retry and load resources**. |
| AWS Console sign-in required | Choose **Sign in again**. Review the locked profile and command, confirm the update and complete browser sign-in. For a role, the CLI renews its Console source profile. The panel returns to the selected role and region for verification. |
| Credential provider failed | Check your configured credential helper locally, then choose **Test connection**. The panel withholds helper output and unknown CLI error text because they may contain private values. |
| Session expired | For an SSO profile choose **Sign in with AWS SSO**. Complete the browser prompt. Polyglot verifies your identity again and reloads resources automatically. For other profiles renew the temporary credentials using your usual method. |
| AWS sign-in profile changed | Polyglot could not verify the original destination after Console renewal. Check the profile and its source roles, then choose **Reload profiles** before reconnecting. |
| AWS identity changed | The profile now resolves to another account or caller. The panel cleared the old results. Reload resources, check the account and role, and select the target again. |
| Cannot verify AWS identity | Check the profile with `aws sts get-caller-identity --profile work`, substituting your profile name. Verify the account and caller with your administrator if the result is incomplete. |
| Credentials missing or profile unavailable | Choose a [sign-in method](#connect-your-account) or **Reload profiles** if you configured the CLI elsewhere. Check the selected name. |
| AWS CLI missing | Choose **Install AWS CLI** for installation instructions. Make sure the app can find the `aws` executable, then reload profiles. |
| Cannot reach AWS or AWS is busy | Check the region and network or wait for throttling to clear. Read-only discovery retries these transient failures up to twice with increasing delays. |
| Access denied on a service | Check the operation in the affected service section and ask your administrator about that permission. Other services remain available. |

If a service denies permission, other services and previously verified rows remain available. After resolving the permission issue, choose **Load more** again to retry the same page.

If a service such as Lambda reports expired credentials, the panel applies the same recovery rules as an AWS STS failure. It clears the old account, pagination tokens and local sessions unless a newer independent check has already verified the caller. After signing in again, reload the resource list.

SSO login starts only when you choose it. Refresh, connection testing and profile reload pause while you finish in the browser. You can switch profiles or regions during sign-in. The original sign-in can finish, but it cannot reload the new selection.

Profiles that share an `sso_session` or a legacy SSO start URL share one pending login in the panel. This includes roles that use an SSO source profile. If you switch to another profile that shares a pending login, the panel shows **Sign-in already in progress**. Finish the browser prompt, then choose **Retry connection** to verify and load the selected profile. If the login fails, choose **Sign in with AWS SSO** to try again. Profiles using a different session can start their own login.

The CLI has up to three minutes to complete an existing SSO session renewal. If the browser does not open, run `aws sso login --profile work` in a terminal, replacing `work` with your SSO profile, then retry in the panel. Quitting Polyglot cancels queued logins and stops any sign-in command the panel is still running. A browser tab that is already open may remain. Close it if you no longer want to sign in.

Open **Technical details** to review the diagnosis. **Copy diagnostics** copies the displayed explanation and authentication type. It excludes raw command output, account IDs, profile names and login codes. **Ask AI to diagnose** previews that same information for confirmation and prepares an editable chat draft. You decide whether to send it.

## Expand the resource browser

Select **Expand resources** next to Refresh. You can resize or maximize the window, drag the divider between the resource list and details, filter by name and switch resource groups. This moves the live browser into the window and keeps the current selection. Closing the window or choosing **Restore AWS sidebar** puts it back. Expanding and restoring preserve the loaded resources. Type a region and press Enter to start the connection check. Choose **Cancel** to stop it. Filtering works locally as you type. Pressing Enter in the filter keeps the current results on screen without refreshing AWS.

## Costs and usage

After the listing finishes, choose **Costs and usage**. Confirm the account and region, select the reports you want and choose **Run report**. The window is resizable and searchable. Only **Run report** requests new data. You can open the window, type in the filter or press Enter in the filter without running another report. AWS may charge for [Cost Explorer](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/pricing/) and [CloudWatch](https://aws.amazon.com/cloudwatch/pricing/) requests.

| Report | Coverage | Read permission |
| --- | --- | --- |
| **Service costs** | Last 30 complete UTC days of unblended cost, grouped by service across all regions. The query filters to the verified account, including when signed into a management account. Commercial AWS partition only. | [`ce:GetCostAndUsage`](https://docs.aws.amazon.com/cli/latest/reference/ce/get-cost-and-usage.html) |
| **Idle resources** | Up to 100 [Compute Optimizer recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html) for the account and region. Shows the finding, estimated monthly savings when provided, lookback and update date. Requires Compute Optimizer enrollment. | [`compute-optimizer:GetIdleRecommendations`](https://docs.aws.amazon.com/cli/latest/reference/compute-optimizer/get-idle-recommendations.html) |
| **Recent activity** | Last 14 complete UTC days. Samples up to 50 loaded resources across EC2, Lambda, RDS, SQS, SNS and application load balancers. | [`cloudwatch:GetMetricData`](https://docs.aws.amazon.com/cli/latest/reference/cloudwatch/get-metric-data.html) |

**How to interpret the results**

The activity summary separates resources with readings from those with missing or unavailable metrics.

| Activity status | Meaning |
| --- | --- |
| **Activity observed** | CloudWatch returned readings with a positive value. |
| **No activity recorded** | The available readings were zero. This does not prove the resource is idle. |
| **No data** | CloudWatch completed the query but returned no readings. |
| **Unavailable** | The metric result was missing, incomplete or inaccessible. Check service access and permissions. |

Only the first two groups count as resources with readings. Use **Idle resources** to see recommendations from Compute Optimizer. The report measures EC2 network bytes received, Lambda invocations, peak RDS connections, messages sent to SQS or published to SNS, and application load balancer requests. Background traffic can count. A zero value, missing data or lack of an idle recommendation cannot establish whether a resource is needed. Check ownership, dependencies, seasonal use and backup requirements before taking action.

Each selected report requests one page. A partial result can omit resources or costs. Billing data can be delayed or estimated. A permissions error in one report leaves the others available. The report cannot change or delete resources. It checks the caller before and after the reads, stays out of the AI panel reader and closes on refresh, account change or lost authentication. **Cancel** stops local requests. AWS may already have processed a request that was sent. Closing or cancelling a report still lets the panel act on an expired session or caller change it has already detected. Unless a newer check verified the account, the panel clears the resource list and shows recovery steps.

## Protect a production account

After checking the account ID, choose **Connection → Mark account as production**. A **PRODUCTION** label appears under the selectors. The **Costs and usage** window updates its production label immediately when you change the setting in the panel. It keeps your report and makes no additional AWS requests. The preference is saved locally by account ID, so it follows the account across profiles, roles and regions. Clear the same option to remove the label.

Panel confirmations for EC2 actions, ECS redeployments, RDS snapshots, Lambda invocations and EKS kubeconfig updates include an explicit production warning. The panel waits for the identity check before allowing confirmation. After you confirm, the panel prepares any local files, such as a Lambda payload, then checks the account and full caller ARN again. It rechecks the production setting immediately before launching the command, including changes from another window.

A caller mismatch or expired credentials block pending launches as soon as the check finishes, even before the panel displays the warning. A later successful check allows new requests. It cannot restart an action or session that the failed check blocked.

If you change the profile, region or production setting before launch, review the account and confirm again. Switching accounts also prevents a previous action from refreshing the new account or changing its status.

Quitting Polyglot stops the panel’s local discovery and read commands and cancels pending launches, including confirmed actions still waiting for an identity or production check. A resource change already submitted to AWS may still complete. Check its outcome in AWS before repeating it. The panel never retries a resource change automatically.

The CLI resolves credentials separately for each command. An identity check cannot lock external credentials between processes or undo a change already sent to AWS. The production marker is a local reminder. AWS permissions, terminal commands and chat tool approvals remain separate.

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
| Storage | **S3 buckets** | the bucket's region, creation date (all regions are listed) |
| Databases | **RDS databases** | status (coloured), engine and class |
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
**Filter resources…** to search loaded names, IDs, services, statuses and information. The **All resources** selector shows counts and lets you narrow the list to Compute, Databases, Storage, Networking, Messaging or Operations. Clear your search to restore collapsed sections.

The list shows how many services are still loading. You can open a resource
as soon as its batch has passed the caller check.

**Large accounts.** Some listings show 200 resources at a time. A heading such as *EC2 (200+)* means more are available. Once the refresh finishes, choose **Load more…** (from 0.18.36). The filter searches loaded pages. It stays active when you fetch another page, even if the first page had no matches. The panel merges and sorts results, keeping firing alarms first. **Refresh** returns to the first page.

ECS has separate limits of 20 clusters and 100 services per cluster. For EKS, ECR, DynamoDB, SQS, SNS and target groups, the panel limits extra status and count lookups to the first twelve rows per fetch.

The account ID and caller identity appear under the selectors. Each
section fails independently: if a profile lacks permission for one
service you see a hint under that section, naming the action that was
refused, and the rest still loads.

Switching profile, region or caller clears the search, its undo and redo history, and the resource counts. The group selector returns to **All resources**. An ordinary refresh for the same caller keeps your search and group selection.

**Select a resource** to see its summary and full CLI output in the details pane. For example, an EC2 summary shows the state, addresses, VPC and security groups. A Lambda summary shows environment variable names, while the full local output can include their values. Use the header buttons to open a larger window, visit the **AWS Console** or prepare a chat draft.

The expanded window is a local snapshot. The AI panel reader excludes it, even when the window is open. Switching accounts or losing the connection closes these snapshots.

When you choose an action such as **Tail logs**, the details pane and its **AWS Console** button follow that action’s resource. A pending lookup from a previous click cannot replace the result. If the resource disappears from the listing, the Console button becomes unavailable.

Choose **Refresh** to reload the listing. A successful EC2 action, ECS deployment or RDS snapshot also triggers an automatic refresh. Both kinds of refresh preserve results for the same caller and selection. For example, if you choose **Tail logs** while an EC2 update is settling, the logs still appear when they arrive. Selecting another resource or switching accounts prevents the older result from replacing your new view. Refreshing never repeats the action.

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

## Connect to EC2 with Session Manager

Right-click a running EC2 instance and choose **Connect via Session Manager (SSM)**. Wait for any account check to finish first. You need the AWS CLI, the Session Manager plugin and access to the target instance.

Polyglot verifies the caller with STS and launches `aws ssm start-session` with the same local executable, working directory, environment, profile and region. It opens a dedicated terminal on Linux and macOS or a new console on Windows. Your existing terminal, including any SSH session, stays untouched. The app's terminal and panel readers exclude the dedicated session output.

A separate status line above the resource count shows the latest session request. A failure message stays visible through resource refreshes. After you resolve the issue, choose **Connect via Session Manager (SSM)** again to retry. You can open sessions for different instances. Selecting the same instance again while it is being verified or while its terminal is open avoids a duplicate launch.

| Status | What to do |
|---|---|
| Verifying session target | Wait for the account check. Resolve any sign-in error before trying again. |
| Session check cancelled by refresh | Wait for the account check to finish, then choose the instance again. Established sessions stay open for the same caller. |
| Could not verify the session target | Verify the account and role, then choose **Connect via Session Manager (SSM)** again. |
| Starting Session Manager | Wait for the CLI to launch. |
| Session Manager running | The local process is running. Wait for a prompt in the dedicated terminal before entering commands. |
| SSM failed | Check the Session Manager plugin installation, your permissions and the instance’s availability in Systems Manager. On Linux and macOS the dedicated terminal retains the CLI message. The panel shows only a general hint. |
| Session Manager ended | Choose the instance again to reconnect. Each attempt verifies the caller again. |

On Windows the app uses `pywin32` to manage the console. The Windows installation includes this dependency. If the local console cannot open, check that the app installation is complete.

**Finish your session before resetting the connection.** Switching the profile, region or caller, testing the connection, reloading profiles, starting sign-in or losing authentication closes the panel's local session windows, including those showing earlier output. Closing a terminal or quitting the app stops the local CLI and its plugin together, even if the CLI has exited first. This cleanup applies to the panel’s local processes. Use the remote shell’s exit command when you finish your work. An ordinary refresh with the same caller leaves established sessions open. The AWS CLI resolves credentials separately for each process, so avoid editing the underlying credential files while connecting.

## Actions (right-click)

Depending on the resource, the menu offers **Open in AWS Console**, **Copy ID / ARN / URL** and **Send details to AI**. The Console opens in your browser, so check its active account separately. **Send details to AI** uses the currently displayed details pane.

- **Lambda** — *Tail logs (last hour)* from CloudWatch, *Configuration*,
  *Invoke…* with a JSON payload (asks for confirmation)
- **EC2** — *Describe*; *Connect via SSH…* (opens the SSH dialog
  pre-filled with the instance address) and *Connect via Session
  Manager (SSM)* for a running instance. See [Connect to EC2 with Session Manager](#connect-to-ec2-with-session-manager) for terminal behavior.
  *Stop*, *Reboot* and *Start* each ask for confirmation.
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
