#!/usr/bin/env python3
"""Create New User Account

This script creates a new user account in the FaultMaven system. It works only
at AUTH_MODE=local, and refuses otherwise.

Roles (ADR-012 D9 keeps these two axes distinct):
    user            baseline authenticated principal
    admin           organization-scoped; full authority inside ONE org
    platform_admin  deployment-scoped operator; cross-tenant reach (implies admin)

Usage:
    # Interactive mode
    python scripts/auth/create_user.py

    # Command-line mode
    python scripts/auth/create_user.py --username alice --email alice@example.com --role user
    python scripts/auth/create_user.py --username bob --role admin
    python scripts/auth/create_user.py --username carol --role platform_admin
"""

import sys
import argparse
from pathlib import Path

# Add project root to Python path
project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.config.settings import AuthMode, get_settings
from faultmaven.config.tenant_context import get_current_enterprise_id
from faultmaven.container import container
from faultmaven.modules.auth.contracts import (
    PLATFORM_ADMIN_ROLE,
    PLATFORM_ADMIN_ROLE_SET,
)

# Role choice -> the roles actually stored on the account.
ROLE_SETS = {
    "user": ["user"],
    "admin": ["user", "admin"],
    PLATFORM_ADMIN_ROLE: PLATFORM_ADMIN_ROLE_SET,
}


async def create_user(
    username: str, email: str = None, display_name: str = None, role: str = "user"
):
    """Create a new user account"""
    print("=" * 80)
    print("Create New User Account")
    print("=" * 80)

    # Initialize container
    print("\nInitializing...")
    await container.initialize()

    # Get user store
    user_store = container.get_user_store()
    if not user_store:
        print("❌ Failed to get user store from container")
        return False

    # Check if user already exists
    print(f"\nChecking if user '{username}' exists...")
    existing_user = await user_store.get_user_by_username(username)
    if existing_user:
        print(f"❌ User '{username}' already exists!")
        print(f"   User ID: {existing_user.user_id}")
        print(f"   Email: {existing_user.email}")
        print(f"   Roles: {existing_user.roles}")
        return False

    # Create user
    print(f"\nCreating user '{username}'...")
    try:
        user = await user_store.create_user(
            username, email, display_name, enterprise_id=get_current_enterprise_id()
        )

        # Set roles based on the requested role
        user.roles = list(ROLE_SETS[role])

        # Update user with correct roles
        user = await user_store.update_user(user)

        print("✅ User created successfully!")
        print()
        print(f"User Details:")
        print(f"  User ID: {user.user_id}")
        print(f"  Username: {user.username}")
        print(f"  Email: {user.email}")
        print(f"  Display Name: {user.display_name}")
        print(f"  Roles: {user.roles}")
        print(f"  Created: {user.created_at}")
        print()
        print("Next steps:")
        print(
            f"  1. Login with: curl -X POST http://localhost:8090/api/v1/auth/dev-login \\"
        )
        print(f"       -H 'Content-Type: application/json' \\")
        print(f'       -d \'{{"username": "{user.username}"}}\'')
        print()
        return True

    except ValueError as e:
        print(f"❌ Validation error: {e}")
        return False
    except Exception as e:
        print(f"❌ Failed to create user: {e}")
        return False


async def interactive_create():
    """Interactive user creation"""
    print("=" * 80)
    print("Create New User Account (Interactive Mode)")
    print("=" * 80)
    print()

    # Get username
    username = input("Username (required): ").strip()
    if not username:
        print("❌ Username is required")
        return False

    # Get email (optional)
    email = input("Email (optional, will auto-generate if empty): ").strip()
    if not email:
        email = None

    # Get display name (optional)
    display_name = input(
        "Display Name (optional, will auto-generate if empty): "
    ).strip()
    if not display_name:
        display_name = None

    # Get role
    role_input = (
        input(f"Role (user/admin/{PLATFORM_ADMIN_ROLE}) [default: user]: ")
        .strip()
        .lower()
    )
    role = role_input if role_input in ROLE_SETS else "user"

    print()
    print("Creating user with:")
    print(f"  Username: {username}")
    print(f"  Email: {email or '(auto-generated)'}")
    print(f"  Display Name: {display_name or '(auto-generated)'}")
    print(f"  Role: {role} (roles: {', '.join(ROLE_SETS[role])})")
    print()

    confirm = input("Create this user? (yes/no): ").strip().lower()
    if confirm not in ["yes", "y"]:
        print("❌ Cancelled")
        return False

    return await create_user(username, email, display_name, role)


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(description="Create a new FaultMaven user account")
    parser.add_argument("--username", "-u", help="Username (required)")
    parser.add_argument(
        "--email", "-e", help="Email address (optional, auto-generated if not provided)"
    )
    parser.add_argument(
        "--display-name",
        "-d",
        help="Display name (optional, auto-generated if not provided)",
    )
    parser.add_argument(
        "--role",
        "-r",
        choices=list(ROLE_SETS),
        default="user",
        help="User role (default: user)",
    )
    parser.add_argument(
        "--interactive",
        "-i",
        action="store_true",
        help="Interactive mode (prompt for all values)",
    )

    args = parser.parse_args()

    require_persistent_database_or_exit()

    mode = get_settings().auth.auth_mode
    if mode != AuthMode.LOCAL:
        sys.exit(
            f"❌ AUTH_MODE is '{mode.value}', not 'local'. Nothing was created.\n"
            "   A person's account is created by their first sign-in through the "
            "identity\n"
            "   provider (docs/operations/account-provisioning.md), an agent's by "
            "fm-provision-service-account."
        )

    # Interactive mode
    if args.interactive or not args.username:
        success = run_with_container(interactive_create(), container=container)
    else:
        # Command-line mode
        success = run_with_container(
            create_user(
                username=args.username,
                email=args.email,
                display_name=args.display_name,
                role=args.role,
            ),
            container=container,
        )

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
