class CredentialsManager:
    def __init__(self):
        self.username = None
        self.password = None
        self.enable   = None

    def get_enable_secret(self):
        """Ask the user for enable secret or use the stored one."""
        if self.enable:
            use_saved = input(f"Use saved enable secret ({self.enable})? (yes/no): ").strip().lower()
            if use_saved == "yes":
                return self.enable

        # Ask for enable secret
        self.enable = input("Enter enable secret: ").strip()

        save_choice = input("Use these credentials for this session? (yes/no): ").strip().lower()
        if saved_choice != "yes":
            self.enable = None
        return self.enable

    def get_credentials(self):
        """Ask the user for credentials or use stored ones."""
        if self.username and self.password:
            use_saved = input(f"Use saved credentials ({self.username})? (yes/no): ").strip().lower()
            if use_saved == "yes":
                return self.username, self.password

        # Ask for new credentials
        self.username = input("Enter username: ").strip()
        self.password = input("Enter password: ").strip()

        save_choice = input("Use these credentials for this session? (yes/no): ").strip().lower()
        if save_choice != "yes":
            self.username = None
            self.password = None

        return self.username, self.password


# Example usage
if __name__ == "__main__":
    creds = CredentialsManager()
    
    for i in range(3):  # Simulate configuring multiple devices
        user, pwd = creds.get_credentials()
        print(f"Configuring device {i+1} with username: {user}")

