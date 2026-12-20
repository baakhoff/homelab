# cc-edge-tls

One publicly trusted Let's Encrypt certificate, `cc-edge`, for a single name,
issued by DNS-01 through the `letsencrypt` ClusterIssuer into the Secret
`cc-edge-tls`. It replaces the staging request `cc-edge-staging` under a
different name and a different Secret. Nothing consumes the certificate or its
Secret: this directory adds no Ingress, route, reader, access grant or other
consumer.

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

## Rolling back

Reverting this change restores the staging request, not a safe fallback:
nothing serves either certificate, and the staging one is untrusted. A revert
does not revoke the production certificate, does not remove it from the
Certificate Transparency logs and need not delete the Secret `cc-edge-tls`.
Never delete the namespace or this directory to roll back: Flux would prune
the namespace and everything in it.
