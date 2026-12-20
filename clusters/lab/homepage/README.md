# Homepage

Homepage is the start page for household apps and lab operations. Both tabs use the same search, quick launch, and Kubernetes status widgets. The first tab is the default.

| Tab | Groups, in display order |
| --- | --- |
| **Everyday** | **Home** (household services), **Play** (music and games), **Library** (photos, documents, maps, and saved content), **Tools** (utilities) |
| **Ops** | **Platform** (infrastructure), **Monitoring** (dashboards and alerts), **Data** (warehouse and pipelines), **Development** (code and automation), **Elsewhere** (bookmarks) |

Service cards use Homepage's native `hairline` style for a thin border. The service groups fit one column on phones, two from 48rem, and four from 80rem, so each tab's four service groups fill a row on wide screens. **Elsewhere** is a separate, compact bookmark row, with two links side by side from 48rem. The stylesheet uses the bundled Homepage markup; it does not add scripts or load assets. Tabs and links remain keyboard operable with visible focus, and the stylesheet respects reduced-motion preferences.

## Updating the dashboard

- Discovered services come from Ingresses annotated with `gethomepage.dev/enabled: "true"`, including Ingresses specified in HelmRelease values. Use an existing group name from the table in `gethomepage.dev/group`, use `gethomepage.dev/name` for the title, and keep `gethomepage.dev/description` short. Preserve `gethomepage.dev/href` exactly when moving a tile, including any path. Preserve health, app, and pod selector annotations too.
- Manual tiles live in `services.yaml` and ordinary outbound links in `bookmarks.yaml`, both supplied by `configmap.yaml`. Keep service and bookmark group names distinct: a service group shadows a same-named bookmark group. Assign every group to a tab in `settings.yaml`; an unassigned group appears on both tabs. Keep existing group names when reorganizing the dashboard because other Ingresses may refer to them.
- If a chart starts defining Homepage Ingress annotations in a non-Ingress manifest, include that specific file in the embedded-source list in `tests/homepage/test_navigation.py`. The tests check public files only.
- When changing ConfigMap data, also bump `homepage.lab/config-revision` on the Deployment's pod template. Files mounted using `subPath` require a new pod to pick up ConfigMap changes.

The Homepage tests are local only; CI does not run them. From the repository root, check the config and public Ingress placement without a cluster:

```sh
uv run --offline --no-project --python 3.13 \
  --with-requirements tests/knowledge-manifests/requirements.txt \
  python -IB -m pytest -p no:cacheprovider -q tests/homepage
```

After reconciliation, check both tabs on a phone and a wide screen, tab through the controls by keyboard, confirm search/quick launch and health indicators still show, and open representative service and bookmark links. The local tests do not render Homepage or check live destinations.
