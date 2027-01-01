# Development

Documentation for FaultMaven contributors.

## Setup

| Document | Description |
|----------|-------------|
| [Environment Variables](./environment-variables.md) | Required configuration |
| [Datetime Standard](./datetime-standard.md) | Date/time handling conventions |
| [Script Usage Guide](./script-usage-guide.md) | `faultmaven.sh`, `faultmaven-dev.sh` and the utility scripts |
| [Local Troubleshooting](./local-troubleshooting.md) | First checks for import, port, database, `lint-imports`, provider and auth problems on a checkout |
| [Module Decomposition](./module-decomposition.md) | Splitting an oversized module with no backward-compat facade left behind: plan, move, rewrite callers, verify, merge |

## Testing

| Document | Description |
|----------|-------------|
| [Testing Documentation](./testing/README.md) | Index of the testing docs |
| [Testing Standards](./testing/standards.md) | Testing requirements and patterns |
| [Architecture Testing Guide](./testing/guide.md) | Testing architectural boundaries |
| [Comprehensive Architecture Testing](./testing/architecture.md) | Container-based and boundary test suites |
| [Modern Test Patterns](./testing/patterns.md) | Modern testing approaches |
| [Performance Testing](./testing/performance.md) | Load and performance tests |

## Technical Reference

| Document                                                    | Description                                             |
|-------------------------------------------------------------|---------------------------------------------------------|
| [Token Estimation](./token-estimation.md)                   | LLM token counting                                      |
| [Structured Output Guide](./structured-output-guide.md)     | LLM structured output implementation (json_schema mode) |
| [API Contract Changes](./api-contract-changes.md)           | Changing the contract the frontends are written against |
| [Runbook Verification](./runbook-verification.md)          | What `verified` means on a shipped runbook, and how it is earned |
| [Issue Processing](../../.claude/commands/process-top-issues.md) | How issues are queued, worked and closed (`/process-top-issues`) |

## Getting Started as a Contributor

1. Read the [Contributing Guide](../CONTRIBUTING.md)
2. Set up your [Environment Variables](./environment-variables.md)
3. Review [Testing Standards](./testing/standards.md)
4. Understand the [Architecture](../architecture/)

## Related Documentation

- **[Architecture](../architecture/)** - System design and decisions
- **[Guides](../guides/)** - How-to guides
