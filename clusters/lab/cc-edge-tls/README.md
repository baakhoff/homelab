# cc-edge-tls

One publicly trusted Let's Encrypt certificate, `cc-edge`, for a single name,
issued by DNS-01 through the `letsencrypt` ClusterIssuer into the Secret
`cc-edge-tls`. It replaces the staging request `cc-edge-staging` under a
different name and a different Secret. `rbac.yaml` adds one reader identity,
`cc-edge-reader`, whose Role allows `get` on that Secret and nothing else.
This directory adds no consumer of the certificate or its Secret: no
workload, Ingress, route, token or other credential, and nothing here runs as
the reader.

## Reconciliation and issuance

Flux applies this directory from `main`; cert-manager then requests the
certificate and generates the Secret, which is not in Flux's inventory. A
successful Flux apply proves the objects were stored, not that a certificate
was issued. To answer the DNS-01 challenge, cert-manager publishes a temporary
TXT record through Cloudflare. Let's Encrypt logs every production certificate
in public Certificate Transparency logs, so once issued, the name in
`certificate.yaml` is publicly discoverable there for good.

## Checking the issuance

None of these reads the Secret or the private key.

- The Certificate `cc-edge` in namespace `cc-edge-tls` has `spec.issuerRef`
  naming the ClusterIssuer `letsencrypt` (group `cert-manager.io`),
  `spec.secretName` `cc-edge-tls`, and `spec.dnsNames` exactly the one name
  in `certificate.yaml`.
- Its `Ready` condition is `True`, with that condition's `observedGeneration`
  equal to the Certificate's `metadata.generation`.
- A CertificateRequest controlled by the Certificate's UID has a
  `cert-manager.io/certificate-revision` annotation equal to the
  Certificate's `status.revision`, and the same `spec.issuerRef`.
- An ACME Order controlled by that CertificateRequest's UID is in state
  `valid`.
- The signed certificate in that CertificateRequest's `status.certificate`
  (public, no key) lists exactly that one name as its subject alternative
  names.

## The retired staging request

Once `cc-edge-staging` is gone from `main`, Flux prunes that Certificate, which
it applied. Deleting a Certificate need not delete its Secret, so
`cc-edge-staging-tls` may remain in the namespace. Never use it: an untrusted
staging CA signed it. Nothing here deletes it automatically.

## The reader

`rbac.yaml` holds three objects, each named `cc-edge-reader`, all in the
namespace `cc-edge-tls`:

- a ServiceAccount with `automountServiceAccountToken: false`;
- a Role with one rule: verb `get` on `secrets` in the core API group, limited
  by `resourceNames` to `cc-edge-tls`;
- a RoleBinding that grants that Role to that ServiceAccount and to no other
  subject.

`get` returns the whole named Secret, private key included, and covers
whatever later replaces it under that name, such as a renewed certificate with
its new key. This Role allows no `list` or `watch`, no `create`, `update`,
`patch`, `delete` or `deletecollection`, and no Secret by any other name, the
retired staging Secret included.

Authorization is additive: the ServiceAccount also holds whatever any other
Role or ClusterRole binding grants it or its groups
(`system:serviceaccounts`, `system:serviceaccounts:cc-edge-tls` and
`system:authenticated`), so its effective permissions can be wider than this
Role. `automountServiceAccountToken: false` is only a default: a Pod can
override it and receive a token.

## Before merging

Flux applies `rbac.yaml` once it reaches `main`, and a RoleBinding refers to
its Role by name. Before merging, the owner checks that `cc-edge-tls` holds no
ServiceAccount, Role or RoleBinding named `cc-edge-reader`, that nothing
already uses that identity, and that no RoleBinding there, under any binding
name and for any subject, refers to the Role `cc-edge-reader`; such a binding
would grant this Role to its subjects. Stop on any collision or inconclusive
check.

## Before anything uses the reader

After Flux has reconciled `rbac.yaml`, and before any token, Pod or other
credential exists for `cc-edge-reader`, the owner checks its effective
permissions, its groups included:

- allowed: `get` on the Secret `cc-edge-tls` in the namespace `cc-edge-tls`;
- denied: `get` on any other Secret name there, `cc-edge-staging-tls`
  included;
- denied: Secrets in any other namespace;
- denied: `list` and `watch` on Secrets, and `create`, `update`, `patch`,
  `delete` and `deletecollection`.

These are permission checks only: none of them reads the Secret. If any result
differs from this list, is incomplete or is unknown, stop: issue no token or
other credential for `cc-edge-reader`.

## Rolling back

### Withdrawing the reader

Withdraw the reader through Git: remove the RoleBinding `cc-edge-reader`
from `rbac.yaml` first and, once Flux has pruned it, check that `get` on
`cc-edge-tls` is denied to the ServiceAccount before removing the Role and the
ServiceAccount. Remove only these objects, never this directory or the
namespace. The certificate and the Secret `cc-edge-tls` stay in place, and
removing the reader cannot recall a copy of the private key already read.

### Reverting the certificate

Reverting the certificate change restores the staging request, not a safe
fallback: nothing in this directory serves either certificate, and the
staging one is untrusted.
A revert does not revoke the production certificate, does not remove it from
the Certificate Transparency logs and need not delete the Secret
`cc-edge-tls`. Withdraw the reader first: its Role names that Secret, which
may remain after its Certificate is gone. Never delete the namespace or this
directory to roll back: Flux would prune the namespace and everything in it.
