# Diagrams

Each diagram explains one part of the design. Diagrams with a Mermaid source (`.mmd`) are rebuilt with `make diagrams`, which needs the draw.io desktop app. The exported `.drawio.png` files embed the diagram, so they also open for editing in draw.io.

| Diagram | Source | What it explains |
| --- | --- | --- |
| [Architecture](architecture.png) | none (drawn by hand) | The AWS services and how a chat turn and a PTO request move through them |
| [PTO request flow](pto-request-flow.png) | none (drawn by hand) | Rules check, manager approval, escalation and the employee's end states |
| [Agent identity flow](agent-identity-flow.drawio.png) | [agent-identity-flow.mmd](agent-identity-flow.mmd) | How the verified Cognito identity goes from API Gateway through the runtime to every tool without passing through the model, and why forged headers have no effect (Gateway request interceptor) |
| [Eval flow](eval-flow.drawio.png) | [eval-flow.mmd](eval-flow.mmd) | How `make eval` scores the agent: checked case file, real sign-in, the deployed runtime or a local model, code-only scoring, and how failures are triaged |
| [PTO submit flow](pto-submit-flow.drawio.png) | [pto-submit-flow.mmd](pto-submit-flow.mmd) | How `submit_pto_request` books time off: confirm first, retries return the stored reply, the rules engine refuses with every reason, and one transaction writes the request, balance hold, idempotency and audit records, or nothing |
| [PTO approval flow](pto-approval-flow.drawio.png) | [pto-approval-flow.mmd](pto-approval-flow.mmd) | How a new pending request starts the approval workflow through the table stream, how the hold step stores the task token and sends notices, how a cancel resumes the workflow, and how the 48 hour timeout escalates to HR while the request stays pending |
| [Web sign-in and inbox flow](web-sign-in-and-inbox.drawio.png) | [web-sign-in-and-inbox.mmd](web-sign-in-and-inbox.mmd) | How the browser signs in on the Cognito hosted page (code with PKCE), calls the inbox API with the access token, and how the JWT authorizer and inbox Lambda list and decide requests and resume the workflow |
| [Tenant onboarding flow](tenant-onboarding.drawio.png) | [tenant-onboarding.mmd](tenant-onboarding.mmd) | How `make onboard` uploads a tenant bundle to the KMS bucket and runs the six idempotent steps (validate, write records, create users, index handbook, set budget, activate) in Step Functions, with retries and a Failed state, and where dev passwords are set |
| [Tenant data access](tenant-data-access.drawio.png) | [tenant-data-access.mmd](tenant-data-access.mmd) | How a tool Lambda assumes its data role with a session policy for the caller's tenant, why another tenant's key, a keyless call and the Lambda's own credentials are all denied by IAM |
| [Guardrail flow](guardrail-flow.drawio.png) | [guardrail-flow.mmd](guardrail-flow.mmd) | How the Bedrock guardrail checks the latest user message and every model reply, what it blocks or masks, the `guardrail_intervened` log, and how a refusal offers `escalate_to_hr`, which writes a ticket item and an HR queue index entry |
