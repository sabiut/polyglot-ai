"""Tool definitions and approval policies for AI function calling."""

# Tool definitions in OpenAI function calling format
TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "file_read",
            "description": "Read the contents of a file at the given path relative to project root. Another folder open in the Explorer is read as ../<folder name>/<path>.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path from project root",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_write",
            "description": "Write content to a file. Creates the file if it doesn't exist, overwrites if it does.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path from project root",
                    },
                    "content": {
                        "type": "string",
                        "description": "The full content to write to the file",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_delete",
            "description": (
                "Delete a single file inside the project root. Refuses directories — "
                "use dir_delete for those. Refuses CI/workflow/hooks paths and symlinks. "
                "Always shows a confirmation dialog before running."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path from project root",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dir_create",
            "description": (
                "Create a directory (and any missing parents) inside the project root. "
                "Idempotent — succeeds silently if the directory already exists."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path from project root",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dir_delete",
            "description": (
                "Recursively delete a directory inside the project root. Requires "
                "'recursive: true' as an explicit safety flag. Refuses the project root "
                "itself, sensitive CI/hooks paths, and symlinks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path from project root",
                    },
                    "recursive": {
                        "type": "boolean",
                        "description": "Must be set to true to confirm recursive deletion",
                    },
                },
                "required": ["path", "recursive"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_search",
            "description": "Search for a text pattern in files under the project root (plain text, not regex).",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Plain text pattern to search for",
                    },
                    "path": {
                        "type": "string",
                        "description": "Subdirectory to search in (optional, defaults to project root). ../<folder name> searches another folder open in the Explorer.",
                    },
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell_exec",
            "description": "Execute a single command in the project directory. Only allowlisted commands are permitted (e.g. git, python, npm, grep, find). Shell operators (&&, |, >, <) are not allowed — use separate calls instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute",
                    },
                    "workdir": {
                        "type": "string",
                        "description": "Working directory relative to project root (optional)",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 30). Use a higher value (e.g. 300) for long-running or interactive commands like playwright codegen.",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_directory",
            "description": "List the contents of a directory as a tree structure.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path (defaults to project root). ../<folder name> lists another folder open in the Explorer.",
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Maximum depth of the tree (default 3)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web for information. Use when you need current docs, error solutions, or API references.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_patch",
            "description": "Apply a targeted search-and-replace edit to a file. Use for small edits. Requires UTF-8 or a supported Python source encoding declaration. If encoding is refused, do not fall back to file_write.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path from project root",
                    },
                    "old_text": {
                        "type": "string",
                        "description": "The exact text to find (must be unique in the file)",
                    },
                    "new_text": {
                        "type": "string",
                        "description": "The replacement text",
                    },
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_status",
            "description": "Run git status --porcelain to show working tree status: staged, unstaged, and untracked files.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_diff",
            "description": "Show git diff of changes. Use mode to choose what to diff.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["working", "staged", "branch"],
                        "description": "working=unstaged, staged=cached, branch=diff against main/master",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_log",
            "description": "Show recent git commit history (last 20 commits, one line each).",
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {
                        "type": "integer",
                        "description": "Number of commits to show (default 20, max 50)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_commit",
            "description": "Stage all changes and commit with the given message. Runs git add -A followed by git commit -m 'message' as two separate commands.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "The commit message",
                    },
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_show_file",
            "description": "Show the contents of a file at a specific git ref (commit, branch, tag). Defaults to HEAD.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File path relative to repo root",
                    },
                    "ref": {
                        "type": "string",
                        "description": "Git ref to show the file at (default HEAD)",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_plan",
            "description": (
                "Create a structured implementation plan. Call this tool in plan mode "
                "to propose a step-by-step plan before writing any code. Each step should "
                "describe one logical unit of work."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short title for the plan",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Brief summary of the overall approach",
                    },
                    "steps": {
                        "type": "array",
                        "description": "Ordered list of implementation steps",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {
                                    "type": "string",
                                    "description": "Short title for this step",
                                },
                                "description": {
                                    "type": "string",
                                    "description": "What this step does and how",
                                },
                                "verification": {
                                    "type": "string",
                                    "description": "Optional project-root check command, e.g. pytest -q. Run via shell_exec. Put prose in description. Use exact mode for a user-specified command.",
                                },
                                "verification_mode": {
                                    "type": "string",
                                    "enum": ["exact", "equivalent"],
                                    "description": "Equivalent permits supported local test aliases and display options for the same runner and targets. Explicit user commands and unsupported forms stay exact.",
                                },
                                "verification_outputs": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Only generated, untracked .txt, .xml or .lcov test reports at root or in reports/ or test-results/. Never list inputs or snapshots.",
                                },
                                "files_affected": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "File paths this step will create or modify",
                                },
                            },
                            "required": ["title", "description"],
                        },
                    },
                },
                "required": ["title", "summary", "steps"],
            },
        },
    },
    # ── Docker tools ────────────────────────────────────────────────
    {
        "type": "function",
        "function": {
            "name": "docker_list_containers",
            "description": "List Docker containers on the local machine with their status, image, and ports. Use this to see what's running.",
            "parameters": {
                "type": "object",
                "properties": {
                    "all": {
                        "type": "boolean",
                        "description": "Include stopped containers (default: true)",
                    },
                    "status": {
                        "type": "string",
                        "description": "Filter by status: running, exited, paused, etc.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "docker_list_images",
            "description": "List Docker images on the local machine with repository, tag, and size.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "docker_container_logs",
            "description": "Get recent logs from a Docker container. Use this to troubleshoot running or crashed containers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "container": {
                        "type": "string",
                        "description": "Container name or ID",
                    },
                    "tail": {
                        "type": "integer",
                        "description": "Number of lines to retrieve (default: 200)",
                    },
                },
                "required": ["container"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "docker_inspect",
            "description": "Get detailed information about a Docker container or image (state, network, mounts, environment).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container or image name/ID",
                    },
                },
                "required": ["name"],
            },
        },
    },
    # ── Kubernetes tools ────────────────────────────────────────────
    {
        "type": "function",
        "function": {
            "name": "k8s_current_context",
            "description": "Get the active Kubernetes cluster context name.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_list_pods",
            "description": "List Kubernetes pods with their status and restart counts. Defaults to all namespaces.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {
                        "type": "string",
                        "description": "Filter to a specific namespace (optional)",
                    },
                    "context": {
                        "type": "string",
                        "description": "kubectl context to use (optional)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_list_deployments",
            "description": "List Kubernetes deployments with ready/desired replica counts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "Specific namespace (optional)"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_list_services",
            "description": "List Kubernetes services with type, cluster IP, and ports.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "Specific namespace (optional)"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_pod_logs",
            "description": "Get recent logs from a Kubernetes pod. Use this to troubleshoot pod issues.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pod": {"type": "string", "description": "Pod name"},
                    "namespace": {"type": "string", "description": "Namespace the pod is in"},
                    "tail": {"type": "integer", "description": "Lines to retrieve (default: 200)"},
                    "container": {
                        "type": "string",
                        "description": "Specific container in pod (optional)",
                    },
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
                "required": ["pod", "namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_describe",
            "description": "Get detailed info for a Kubernetes resource (pod, deployment, service, etc.) including events.",
            "parameters": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "description": "Resource type: pod, deployment, service, configmap, etc.",
                    },
                    "name": {"type": "string", "description": "Resource name"},
                    "namespace": {"type": "string", "description": "Namespace"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
                "required": ["type", "name", "namespace"],
            },
        },
    },
    # ── Database tools ──────────────────────────────────────────────
    {
        "type": "function",
        "function": {
            "name": "db_list_connections",
            "description": "List available database connections configured in the app.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "db_get_schema",
            "description": "Get the schema (tables, columns, types) of a database connection. Use this to understand what's in a database before querying.",
            "parameters": {
                "type": "object",
                "properties": {
                    "connection": {
                        "type": "string",
                        "description": "Name of the database connection",
                    },
                },
                "required": ["connection"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "db_query",
            "description": "Execute a SQL query against a database connection. Only read-only queries (SELECT, SHOW, DESCRIBE, EXPLAIN) are allowed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "connection": {
                        "type": "string",
                        "description": "Name of the database connection",
                    },
                    "sql": {"type": "string", "description": "The SQL query to execute"},
                    "max_rows": {
                        "type": "integer",
                        "description": "Max rows to return (default: 100)",
                    },
                },
                "required": ["connection", "sql"],
            },
        },
    },
    # ── Mutating Docker tools (require approval) ────────────────────
    {
        "type": "function",
        "function": {
            "name": "docker_restart",
            "description": "Restart a Docker container. Use this to fix transient issues like memory leaks or stuck processes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "container": {"type": "string", "description": "Container name or ID"},
                },
                "required": ["container"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "docker_stop",
            "description": "Stop a running Docker container.",
            "parameters": {
                "type": "object",
                "properties": {
                    "container": {"type": "string", "description": "Container name or ID"},
                },
                "required": ["container"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "docker_start",
            "description": "Start a stopped Docker container.",
            "parameters": {
                "type": "object",
                "properties": {
                    "container": {"type": "string", "description": "Container name or ID"},
                },
                "required": ["container"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "docker_remove",
            "description": "Remove a Docker container or image. Container must be stopped unless force=true.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Container or image name/ID"},
                    "is_image": {
                        "type": "boolean",
                        "description": "Set true to remove an image instead of a container",
                    },
                    "force": {"type": "boolean", "description": "Force removal even if running"},
                },
                "required": ["name"],
            },
        },
    },
    # ── Mutating Kubernetes tools (require approval) ────────────────
    {
        "type": "function",
        "function": {
            "name": "k8s_delete_pod",
            "description": "Delete a pod. Kubernetes will recreate it if managed by a deployment. Use this to force a pod restart.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pod": {"type": "string", "description": "Pod name"},
                    "namespace": {"type": "string", "description": "Namespace"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
                "required": ["pod", "namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "aws_cli",
            "description": (
                "Run an AWS CLI command using the user's own credentials/profile. "
                "Give the command WITHOUT the leading 'aws', e.g. "
                "'ec2 describe-instances --max-items 5' or 'lambda list-functions'. "
                "Output is JSON unless you pass --output. Read-only calls "
                "(describe-*, list-*, get-*, s3 ls, logs tail) run immediately. The user "
                "is asked for approval first for anything that changes state, returns "
                "stored data or credentials (dynamodb scan/query/get-item, secrets, "
                "tokens), reads a local file (file://) or writes one (an outfile)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "AWS CLI arguments, without 'aws'",
                    },
                    "profile": {
                        "type": "string",
                        "description": (
                            "AWS profile name. Optional: defaults to the profile "
                            "selected in the AWS panel, else the CLI's default profile"
                        ),
                    },
                    "region": {
                        "type": "string",
                        "description": (
                            "AWS region, e.g. us-east-1. Optional: defaults to the "
                            "region selected in the AWS panel"
                        ),
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "aws_logs_tail",
            "description": (
                "Fetch recent CloudWatch Logs from a log group, e.g. "
                "'/aws/lambda/my-function'. Read-only. Use it to diagnose Lambda, "
                "ECS or API Gateway errors."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "log_group": {"type": "string", "description": "Log group name"},
                    "since": {
                        "type": "string",
                        "description": "How far back, e.g. 10m, 1h, 2d (default 1h)",
                    },
                    "filter": {
                        "type": "string",
                        "description": "CloudWatch filter pattern, e.g. ERROR (optional)",
                    },
                    "profile": {"type": "string", "description": "AWS profile (optional)"},
                    "region": {"type": "string", "description": "AWS region (optional)"},
                },
                "required": ["log_group"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_restart_deployment",
            "description": "Trigger a rolling restart of a deployment (graceful pod replacement).",
            "parameters": {
                "type": "object",
                "properties": {
                    "deployment": {"type": "string", "description": "Deployment name"},
                    "namespace": {"type": "string", "description": "Namespace"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
                "required": ["deployment", "namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_scale_deployment",
            "description": "Scale a deployment to a specific number of replicas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "deployment": {"type": "string", "description": "Deployment name"},
                    "namespace": {"type": "string", "description": "Namespace"},
                    "replicas": {"type": "integer", "description": "Desired replica count"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
                "required": ["deployment", "namespace", "replicas"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "k8s_apply",
            "description": "Apply a Kubernetes manifest from YAML content or a file path. Creates or updates resources.",
            "parameters": {
                "type": "object",
                "properties": {
                    "yaml": {"type": "string", "description": "YAML manifest content"},
                    "file": {"type": "string", "description": "Path to a manifest file"},
                    "context": {"type": "string", "description": "kubectl context (optional)"},
                },
            },
        },
    },
    # ── Mutating database tool (requires approval) ──────────────────
    {
        "type": "function",
        "function": {
            "name": "db_execute",
            "description": "Execute a write SQL statement (INSERT, UPDATE, DELETE, CREATE, ALTER, DROP). Destructive — requires user approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "connection": {"type": "string", "description": "Database connection name"},
                    "sql": {"type": "string", "description": "SQL statement to execute"},
                },
                "required": ["connection", "sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "terminal_read",
            "description": (
                "Read the tail of the user's integrated Terminal panel — "
                "scrollback plus the visible screen, as plain text. Call "
                "this whenever the user refers to their terminal, a command "
                "they just ran, an error they're looking at, or asks 'can "
                "you see my terminal?'. Read-only: it never types into or "
                "otherwise affects the terminal. Returns available=false "
                "when no terminal is running."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "lines": {
                        "type": "integer",
                        "description": (
                            "How many lines from the end of the buffer to "
                            "return. Default 100, max 1000."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "panel_read",
            "description": (
                "Look at one of the app's panels: returns what it is showing "
                "right now as plain text (its lists, tables and trees with "
                "the selected rows marked, labels, chosen filters, the open "
                "tab). Call this whenever the user refers to a panel or to "
                "something on screen in one ('the Docker panel', 'what I "
                "selected in Git', 'can you see the AWS panel?'), and before "
                "saying you cannot see a panel. The PANEL STATE block in the "
                "system prompt lists the panels and says which is in front. "
                "Read-only: it never clicks or changes anything. For the "
                "terminal use terminal_read instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "panel": {
                        "type": "string",
                        "description": (
                            "Which panel, by name, e.g. 'docker', 'git', 'aws', "
                            "'kubernetes', 'files', 'tests'. Leave out for the "
                            "panel the user has in front."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_review_findings",
            "description": (
                "Return findings from the most recent code review run in the "
                "Code Review panel (diff review or IaC security scan — "
                "Terraform, Kubernetes, Dockerfile, Docker Compose, Helm). "
                "The PANEL STATE block in the system prompt advertises when "
                "a review is available. Use this tool to drill into specific "
                "issues by severity or file. If no review has been run this "
                "session, the tool returns available=false and you should "
                "ask the user to run a review from the panel."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "description": (
                            "Filter by severity. One of 'critical', 'high', "
                            "'medium', 'low', 'info', or the shorthand 'high+' "
                            "which matches both critical and high. Omit to "
                            "return all severities."
                        ),
                    },
                    "file": {
                        "type": "string",
                        "description": (
                            "Substring match on the finding's file path "
                            "(case-sensitive). e.g. 'docker-compose.prod.yml'."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max findings to return. Default 20, max 100.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_get_state",
            "description": (
                "Read the Arduino panel's current state as JSON: the loaded "
                "project (entry file, language, code preview), the connected "
                "board (display name, FQBN, port), upload-readiness, and the "
                "full list of currently-detected boards. The system prompt's "
                "PANEL STATE block already shows the most important parts; "
                "use this tool when you need a fresh re-read mid-conversation "
                "(e.g. after the user says they just plugged a board in) or "
                "when you need to enumerate all attached boards rather than "
                "the single preferred one."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_list_boards",
            "description": (
                "Enumerate every microcontroller board currently connected "
                "over USB. Returns plain text — board name, FQBN, and serial "
                "port for each. Useful when the user has multiple boards "
                "plugged in and you need to confirm which one to target."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_compile",
            "description": (
                "Compile the C++ Arduino sketch currently loaded in the "
                "Arduino panel using arduino-cli. Reads the project from the "
                "panel's published state — DO NOT pass file paths; the panel "
                "is the source of truth. The board's FQBN is taken from the "
                "panel too, but you can override with the ``fqbn`` argument "
                "(e.g. when the panel hasn't detected the board yet but the "
                "user told you what they have). Returns plain-language status "
                "plus, on failure, the first 4 KB of compiler output. This "
                "tool requires user approval before it runs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fqbn": {
                        "type": "string",
                        "description": (
                            "Optional Fully-Qualified Board Name override "
                            "(e.g. ``arduino:avr:uno``, ``esp32:esp32:esp32``). "
                            "When omitted, uses whatever the panel detected."
                        ),
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_list_starters",
            "description": (
                "Return the bundled starter project catalogue as JSON: "
                "slug, name, blurb, language, and supported boards. "
                "Use this to recommend a starter to the user before "
                "calling arduino_load_starter."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_load_starter",
            "description": (
                "Copy one of the bundled starter projects into a folder "
                "and load it as the current Arduino-panel project. Use "
                "this when the user asks 'set up a Blink project' or "
                "similar. Call arduino_list_starters first if you need "
                "to know the available slugs. Side effects: creates "
                "files inside ``<target_dir>/<starter-name>/``. The "
                "panel updates so the next message's PANEL STATE shows "
                "the new project. Requires user approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "slug": {
                        "type": "string",
                        "description": (
                            "Starter slug (e.g. ``blink-cpp``, "
                            "``hello-serial-cpp``, ``rgb-rainbow-circuitpython``)."
                        ),
                    },
                    "target_dir": {
                        "type": "string",
                        "description": (
                            "Optional parent folder for the new project. "
                            "Defaults to the current project root's "
                            "parent, or the user's home directory."
                        ),
                    },
                },
                "required": ["slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_create_blank",
            "description": (
                "Scaffold a blank Arduino project with minimal "
                "boilerplate (empty ``setup()`` / ``loop()`` for C++; a "
                "single ``print()`` for Python). Use this when the user "
                "wants to write their own code from scratch rather "
                "than start from a sample. Refuses to overwrite an "
                "existing entry file. Requires user approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "Project name. Used as the folder name "
                            "and (for C++) the .ino filename. Spaces "
                            "become underscores; punctuation is stripped."
                        ),
                    },
                    "language": {
                        "type": "string",
                        "enum": ["cpp", "micropython", "circuitpython"],
                        "description": "The target language.",
                    },
                    "target_dir": {
                        "type": "string",
                        "description": "Optional parent folder; same default as arduino_load_starter.",
                    },
                },
                "required": ["name", "language"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "arduino_upload",
            "description": (
                "Upload the loaded project to the connected microcontroller. "
                "Branches by language: C++ projects compile then upload via "
                "arduino-cli, MicroPython projects copy via mpremote and "
                "soft-reset, CircuitPython projects copy ``code.py`` to the "
                "CIRCUITPY USB drive. Reads project / board / port from the "
                "panel's published state — pass arguments only to override. "
                "Returns plain-language status; on failure, includes the "
                "first 4 KB of toolchain output. Requires user approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fqbn": {
                        "type": "string",
                        "description": "Override the FQBN (C++ only).",
                    },
                    "port": {
                        "type": "string",
                        "description": (
                            "Override the serial port (C++ / MicroPython). "
                            "e.g. ``/dev/ttyUSB0`` on Linux, ``COM3`` on "
                            "Windows."
                        ),
                    },
                    "drive": {
                        "type": "string",
                        "description": (
                            "Path to the CIRCUITPY USB drive (CircuitPython "
                            "only). e.g. ``/run/media/USER/CIRCUITPY``."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
]

# Tool approval policy — explicit categorization.
#
# AUTO_APPROVE: read-only, local-only tools that cannot modify state or
#               send data externally. Safe to run without user confirmation.
#
# REQUIRES_APPROVAL: tools that write files, execute commands, make network
#                    requests, or modify git state. Always require user
#                    confirmation before execution.
#
# Any tool not listed in either set defaults to REQUIRES_APPROVAL (fail-safe).

AUTO_APPROVE = {
    "file_read",
    "file_search",
    "list_directory",
    "git_status",
    "git_diff",
    "git_log",
    "git_show_file",
    "create_plan",
    "web_search",  # read-only external fetch; auto-approved for UX
    # dir_create is low-risk and auto-approved. All other file/dir
    # mutations require explicit UI approval (see REQUIRES_APPROVAL).
    "dir_create",
    # Docker read-only tools
    "docker_list_containers",
    "docker_list_images",
    "docker_container_logs",
    "docker_inspect",
    # Kubernetes read-only tools
    "k8s_current_context",
    "k8s_list_pods",
    "k8s_list_deployments",
    "k8s_list_services",
    "k8s_pod_logs",
    "k8s_describe",
    # Database read-only tools (metadata only — db_query requires approval
    # because it touches arbitrary user data and SQL read-only heuristics
    # can be bypassed by creatively-crafted queries).
    "db_list_connections",
    "db_get_schema",
    # Panel state (read-only snapshot of UI state)
    "get_review_findings",
    # Terminal buffer read — same trust level as the user's existing
    # "Send selection to AI" action, just without the manual selection.
    "terminal_read",
    # Arduino — read-only state inspection. No filesystem writes,
    # no subprocess that mutates anything.
    "arduino_get_state",
    "arduino_list_boards",
    "arduino_list_starters",
    # AWS — CloudWatch log fetch only reads. (``aws_cli`` is in
    # REQUIRES_APPROVAL; the registry auto-approves its read-only
    # sub-commands per call, see ToolRegistry._is_aws_read_only.)
    "aws_logs_tail",
}
REQUIRES_APPROVAL = {
    # Looking at a panel. Listed here so that it asks by default; the
    # registry lets it through without a prompt for every panel except
    # one that shows the user's own data (the Database panel's query
    # results). See ToolRegistry._is_open_panel_read.
    "panel_read",
    # ``shell_exec`` and ``git_commit`` stay on approval because they
    # can do truly arbitrary things (network, git push, system mods,
    # rewriting history) that the file-mutation tools cannot. One
    # explicit click for a shell command is worth the friction.
    "shell_exec",
    "git_commit",
    # File / directory mutations — require explicit UI approval so a
    # prompt-injected or mistaken model can't modify/delete files
    # without a real confirmation dialog.
    "file_write",
    "file_patch",
    "file_delete",
    "dir_delete",
    # Mutating Docker tools
    "docker_restart",
    "docker_stop",
    "docker_start",
    "docker_remove",
    # Mutating Kubernetes tools
    "k8s_delete_pod",
    "k8s_restart_deployment",
    "k8s_scale_deployment",
    "k8s_apply",
    # Database mutating AND read tools — both require approval so the user
    # sees the exact SQL before it runs.
    "db_query",
    "db_execute",
    # Arduino — compile shells out to ``arduino-cli`` and upload
    # writes flash to a physical board. Both run user-visible
    # subprocesses and should be confirmed.
    "arduino_compile",
    "arduino_upload",
    # AWS — anything that can change cloud state. Read-only calls are
    # auto-approved per invocation by the registry.
    "aws_cli",
    # Scaffold tools — they mutate the filesystem, so the user
    # should see exactly what's about to be created.
    "arduino_load_starter",
    "arduino_create_blank",
}
