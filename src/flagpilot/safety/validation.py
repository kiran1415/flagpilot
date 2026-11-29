from jsonschema import Draft202012Validator

from flagpilot.tools.base import Blocked

# Exact, reviewed operation identities. Discovery can only narrow these sets.
MCP_READ = frozenset(
    [
        "get_environment_feature_version_states",
        "get_environment_feature_versions",
        "get_feature_flag",
        "get_project",
        "get_project_segment",
        "list_environments",
        "list_feature_multivariate_options",
        "list_feature_segments",
        "list_organizations",
        "list_project_environments",
        "list_project_features",
        "list_project_segments",
        "list_projects_in_organization",
        "get_feature_evaluation_data",
        "get_feature_lifecycle_counts",
        "list_project_release_pipelines",
        "get_release_pipeline",
    ]
)
MCP_WRITE = frozenset(
    [
        "create_environment_feature_version",
        "create_environment_feature_version_state",
        "create_feature",
        "create_feature_multivariate_option",
        "create_project_segment",
        "create_segment_override",
        "delete_feature_multivariate_option",
        "delete_feature",
        "delete_feature_segment",
        "publish_environment_feature_version",
        "update_environment_feature_state",
        "update_environment_feature_version_state",
        "update_feature",
        "update_feature_multivariate_option",
        "update_feature_state",
        "update_project_segment",
        "add_feature_to_release_pipeline",
        "create_environment_feature_change_request",
    ]
)

CLI_READ = frozenset(
    """
config,auth status,project list,project get,environment list,environment get,
organisation list,organization list,feature list,feature get,flag list,flag get,
feature variant list,segment list,segment get
""".replace("\n", "").split(",")
)
CLI_WRITE = frozenset(
    """
feature create,feature update,feature delete,flag enable,flag disable,flag update,flag delete,
feature variant add,feature variant update,feature variant delete
""".replace("\n", "").split(",")
)


def validate(schema, arguments):
    if not isinstance(arguments, dict) or not Draft202012Validator(schema).is_valid(
        arguments
    ):
        raise Blocked("Arguments do not match the discovered tool schema.")


def local_refs_only(node):
    if isinstance(node, list):
        return all(local_refs_only(x) for x in node)
    if isinstance(node, dict):
        return all(
            (
                k not in {"$ref", "$dynamicRef", "$recursiveRef"}
                or isinstance(v, str)
                and v.startswith("#")
            )
            and k != "$id"
            and local_refs_only(v)
            for k, v in node.items()
        )
    return True
