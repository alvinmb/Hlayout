# Signing HLayout's Windows release with SignPath Foundation

The release workflow (`.github/workflows/build-installers.yml`) signs in two
rounds: `hlayout.exe` first, so the portable zip and the installer carry the
signed exe, then the Inno Setup installer. Each signing request waits for
manual approval in SignPath (README, "Code signing policy").

Until the settings below exist, releases build unsigned exactly as before.
Test builds (no tag / no release_tag) are never sent for signing.

## Once SignPath Foundation accepts the project

1. In SignPath:
   - Add the **GitHub.com trusted build system** to the organization and
     link it to the HLayout project.
   - Create two artifact configurations, pasting the XML from this folder:
     slug `hlayout-exe` (hlayout-exe.xml) and slug `hlayout-installer`
     (hlayout-installer.xml).
   - Note the signing policy slug (normally `release-signing`).
   - Create an API token for a user with submitter rights on the project.
2. In GitHub, repository **Settings > Secrets and variables > Actions**:
   - Secret `SIGNPATH_API_TOKEN` = the API token.
   - Variables `SIGNPATH_ORGANIZATION_ID`, `SIGNPATH_PROJECT_SLUG`,
     `SIGNPATH_POLICY_SLUG`.
3. Push the next release tag. Approve the two requests in SignPath when the
   build stops for them (it waits up to 2 hours each).

## Notes

- Every job must run on GitHub-hosted runners (they do).
- `hlayout.exe` and the installer both carry ProductName "HLayout" and the
  release version (packaging/hlayout.spec, installer.iss); the artifact
  configurations check the product name.
- Linux and macOS packages are not signed by SignPath.
