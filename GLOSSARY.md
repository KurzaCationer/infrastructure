# Infrastructure

This project hosts applications for the owner and trusted collaborators. It also gives the owner practical experience running the services those applications depend on.

## Language

**Platform**:
The shared environment in which the owner and trusted collaborators run their applications.

**Infrastructure operator**:
The person responsible for running the **Platform**. The owner can fill this role or entrust it to someone else.
_Avoid_: Owner when referring to the operating role

**Hosted application**:
An application that the owner or a trusted collaborator runs on the **Platform** for its users.

**Application maintainer**:
The person responsible for releases of a **Hosted application** within the scope approved by the **Infrastructure operator**.

**DNS account**:
The set of domains that the **Infrastructure operator** delegates together for publishing **Hosted applications**. It can cover more than one domain.

**Shared sign-in**:
An invitation-only identity service. A person has one account and separate access grants for each participating application.

**Fresh installation**:
A new **Platform** with no previous accounts or application data.

**Full rebuild**:
Recovery of the **Platform**, its **Hosted applications** and their data after losing the hosting project. A **Fresh installation** alone leaves that recovery incomplete.

**Recovery rehearsal**:
A trial of a **Full rebuild** in a temporary environment isolated from production.

**Foundation**:
The durable, account-level cloud resources and backup stores that outlive a **Fresh installation** or **Full rebuild** and are never torn down with the **Platform**.
_Avoid_: Bootstrap, base cluster
