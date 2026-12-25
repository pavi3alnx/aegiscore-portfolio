export type Role = "REQUESTER" | "APPROVER" | "ADMIN";
export interface User {
  id: string;
  email: string;
  displayName: string;
  isActive?: boolean;
  roles: Role[];
}
export interface LoginResponse {
  expiresIn: number;
  csrfToken: string;
  user: User;
}
