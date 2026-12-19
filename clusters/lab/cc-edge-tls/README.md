# cc-edge-tls

One Let's Encrypt staging certificate, `cc-edge-staging`, for a single name,
issued by DNS-01 through the `letsencrypt-staging` ClusterIssuer. Browsers and
operating systems do not trust staging certificates, and nothing consumes this
one or its Secret, `cc-edge-staging-tls`.

## Reconciliation

Flux applies this directory from `main`; cert-manager then requests the
certificate and generates the Secret, which is not in Flux's inventory. A
successful Flux apply does not prove issuance. DNS-01 can publish temporary
TXT records while a challenge is answered.

## Checking the first issuance

- The Certificate's `spec.issuerRef` names the ClusterIssuer
  `letsencrypt-staging`.
- Its `Ready` condition is `True`, with that condition's `observedGeneration`
  equal to the Certificate's `metadata.generation`.
- A CertificateRequest controlled by the Certificate's UID has a
  `cert-manager.io/certificate-revision` annotation equal to the
  Certificate's `status.revision`.
- An ACME Order controlled by that CertificateRequest's UID is in state
  `valid`.

## Removing it

Deleting `certificate.yaml` makes Flux delete the Certificate, but that need
not delete the Secret `cc-edge-staging-tls`. Deleting the whole directory
makes Flux prune the namespace, which deletes everything in it, the Secret
included.
