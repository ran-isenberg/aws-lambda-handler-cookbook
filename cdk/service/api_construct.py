import json
from collections import defaultdict
from itertools import pairwise
from typing import cast

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Size, Stack, aws_apigateway
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as _lambda
from aws_cdk import aws_logs as logs
from aws_cdk.aws_lambda_python_alpha import PythonLayerVersion
from constructs import Construct

import cdk.service.constants as constants
from cdk.service.api_db_construct import ApiDbConstruct
from cdk.service.lambda_managed_instance_construct import LambdaManagedInstanceConstruct
from cdk.service.monitoring import CrudMonitoring
from cdk.service.waf_construct import WafToApiGatewayConstruct


class ApiConstruct(Construct):
    LAMBDA_RUNTIME = _lambda.Runtime.PYTHON_3_15
    LAMBDA_ARCHITECTURE = _lambda.Architecture.ARM_64
    LAMBDA_LOGGING_FORMAT = _lambda.LoggingFormat.JSON

    def __init__(
        self,
        scope: Construct,
        id_: str,
        appconfig_app_name: str,
        is_production_env: bool,
        user_pool_id: str,
        user_pool_client_id: str,
        user_pool_jwks: str,
    ) -> None:
        super().__init__(scope, id_)
        self.id_ = id_
        # Cognito details needed by the Lambdas to verify access tokens (Powertools JWTVerifier)
        self.auth_env_vars = {
            'COGNITO_USER_POOL_ID': user_pool_id,
            'COGNITO_CLIENT_ID': user_pool_client_id,
        }
        # the list Lambda (managed instances VPC) has no internet access, so it gets the JWKS instead of fetching it
        self.user_pool_jwks = user_pool_jwks
        self.api_db = ApiDbConstruct(self, f'{id_}db')
        self.lambda_role = self._build_lambda_role(self.api_db.db, self.api_db.idempotency_db)
        self.common_layer = self._build_common_layer()
        self.rest_api = self._build_api_gw()
        api_resource: aws_apigateway.Resource = self.rest_api.root.add_resource('api')
        orders_resource = api_resource.add_resource(constants.GW_RESOURCE)
        self.create_order_func = self._add_post_lambda_integration(
            orders_resource, self.lambda_role, self.api_db.db, appconfig_app_name, self.api_db.idempotency_db
        )
        self.get_order_role = self._build_get_lambda_role(self.api_db.db)
        self.delete_order_role = self._build_delete_lambda_role(self.api_db.db)
        order_id_resource = orders_resource.add_resource('{order_id}')
        self.get_order_func = self._add_get_lambda_integration(order_id_resource, self.get_order_role, self.api_db.db)
        self.delete_order_func = self._add_delete_lambda_integration(order_id_resource, self.delete_order_role, self.api_db.db)
        self.managed_instance = LambdaManagedInstanceConstruct(
            self,
            f'{id_}ManagedInstance',
            architecture=self.LAMBDA_ARCHITECTURE,
            availability_zones=constants.MANAGED_INSTANCE_AVAILABILITY_ZONES,
        )
        self.list_order_role = self._build_list_lambda_role(self.api_db.db)
        self.list_order_func = self._add_list_lambda_integration(orders_resource, self.list_order_role, self.api_db.db, self.managed_instance)
        self._build_swagger_endpoints(rest_api=self.rest_api, dest_func=self.create_order_func)
        self.monitoring = CrudMonitoring(
            self,
            id_,
            self.rest_api,
            self.api_db.db,
            self.api_db.idempotency_db,
            [
                self.create_order_func,
                self.get_order_func,
                self.delete_order_func,
                self.list_order_func,
            ],
        )

        if is_production_env:
            # add WAF
            self.waf = WafToApiGatewayConstruct(self, f'{id_}waf', self.rest_api)

        # last, after every API Gateway method (and its Lambda permissions) is defined
        self._serialize_lambda_permissions()

    def _serialize_lambda_permissions(self) -> None:
        """Make CloudFormation create and delete the Lambda permissions of each function one at a time.

        Every LambdaIntegration adds two AWS::Lambda::Permission resources (the stage and the console test invoke),
        so the create order function, which also serves the swagger routes, has eight. CloudFormation changes them
        in parallel, and Lambda can refuse a concurrent change of the same resource policy with a 409
        'The function could not be updated due to a concurrent update operation', which fails the deploy or
        leaves the stack in DELETE_FAILED. A DependsOn chain per function orders the changes.
        """
        permissions_by_function: dict[str, list[_lambda.CfnPermission]] = defaultdict(list)
        for node in self.node.find_all():
            if isinstance(node, _lambda.CfnPermission):
                function_key = json.dumps(Stack.of(self).resolve(node.function_name), sort_keys=True)
                permissions_by_function[function_key].append(node)
        for permissions in permissions_by_function.values():
            for previous, current in pairwise(permissions):
                current.add_dependency(previous)

    def _build_swagger_endpoints(self, rest_api: aws_apigateway.RestApi, dest_func: _lambda.Function) -> None:
        # GET /swagger
        swagger_resource: aws_apigateway.Resource = rest_api.root.add_resource(constants.SWAGGER_RESOURCE)
        swagger_resource.add_method(http_method='GET', integration=aws_apigateway.LambdaIntegration(handler=dest_func))
        # GET /swagger.css
        swagger_resource_css = rest_api.root.add_resource(constants.SWAGGER_CSS_RESOURCE)
        swagger_resource_css.add_method(http_method='GET', integration=aws_apigateway.LambdaIntegration(handler=dest_func))
        # GET /swagger.js
        swagger_resource_js = rest_api.root.add_resource(constants.SWAGGER_JS_RESOURCE)
        swagger_resource_js.add_method(http_method='GET', integration=aws_apigateway.LambdaIntegration(handler=dest_func))

        CfnOutput(self, id=constants.SWAGGER_URL, value=f'{rest_api.url}swagger').override_logical_id(constants.SWAGGER_URL)

    def _build_api_gw(self) -> aws_apigateway.RestApi:
        rest_api: aws_apigateway.RestApi = aws_apigateway.RestApi(
            self,
            'service-rest-api',
            rest_api_name='Service Rest API',
            description='This service handles /api/orders requests',
            deploy_options=aws_apigateway.StageOptions(throttling_rate_limit=2, throttling_burst_limit=10),
            cloud_watch_role=False,
        )

        CfnOutput(self, id=constants.APIGATEWAY, value=rest_api.url).override_logical_id(constants.APIGATEWAY)
        return rest_api

    def _build_lambda_role(self, db: dynamodb.TableV2, idempotency_table: dynamodb.TableV2) -> iam.Role:
        return iam.Role(
            self,
            constants.SERVICE_ROLE_ARN,
            assumed_by=iam.ServicePrincipal('lambda.amazonaws.com'),
            inline_policies={
                'dynamic_configuration': iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=['appconfig:GetLatestConfiguration', 'appconfig:StartConfigurationSession'],
                            resources=['*'],
                            effect=iam.Effect.ALLOW,
                        )
                    ]
                ),
                'dynamodb_db': iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=['dynamodb:PutItem'],
                            resources=[db.table_arn],
                            effect=iam.Effect.ALLOW,
                        )
                    ]
                ),
                'idempotency_table': iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=['dynamodb:PutItem', 'dynamodb:GetItem', 'dynamodb:UpdateItem', 'dynamodb:DeleteItem'],
                            resources=[idempotency_table.table_arn],
                            effect=iam.Effect.ALLOW,
                        )
                    ]
                ),
            },
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(managed_policy_name=(f'service-role/{constants.LAMBDA_BASIC_EXECUTION_ROLE}'))
            ],
        )

    def _build_common_layer(self) -> PythonLayerVersion:
        return PythonLayerVersion(
            self,
            f'{self.id_}{constants.LAMBDA_LAYER_NAME}',
            entry=constants.COMMON_LAYER_BUILD_FOLDER,
            compatible_runtimes=[self.LAMBDA_RUNTIME],
            removal_policy=RemovalPolicy.DESTROY,
            description='Common layer for the service',
            compatible_architectures=[self.LAMBDA_ARCHITECTURE],
            bundling={
                'platform': 'linux/arm64',
            },
        )

    def _add_post_lambda_integration(
        self,
        api_resource: aws_apigateway.Resource,
        role: iam.Role,
        db: dynamodb.TableV2,
        appconfig_app_name: str,
        idempotency_table: dynamodb.TableV2,
    ) -> _lambda.Function:
        # Create a custom log group with explicit retention settings
        log_group = logs.LogGroup(
            self,
            f'{constants.CREATE_LAMBDA}LogGroup',
            retention=logs.RetentionDays.ONE_DAY,
            removal_policy=RemovalPolicy.DESTROY,
        )

        lambda_function = _lambda.Function(
            self,
            constants.CREATE_LAMBDA,
            runtime=self.LAMBDA_RUNTIME,
            code=_lambda.Code.from_asset(constants.BUILD_FOLDER),
            handler='service.handlers.handle_create_order.lambda_handler',
            environment={
                constants.POWERTOOLS_SERVICE_NAME: constants.SERVICE_NAME,  # for logger, tracer and metrics
                constants.POWER_TOOLS_LOG_LEVEL: 'INFO',  # for logger
                'CONFIGURATION_APP': appconfig_app_name,  # for feature flags
                'CONFIGURATION_ENV': constants.ENVIRONMENT,  # for feature flags
                'CONFIGURATION_NAME': constants.CONFIGURATION_NAME,  # for feature flags
                'CONFIGURATION_MAX_AGE_MINUTES': constants.CONFIGURATION_MAX_AGE_MINUTES,  # for feature flags
                'REST_API': 'https://www.ranthebuilder.cloud/api',  # for env vars example
                'ROLE_ARN': 'arn:partition:service:region:account-id:resource-type:resource-id',  # for env vars example
                'TABLE_NAME': db.table_name,
                'IDEMPOTENCY_TABLE_NAME': idempotency_table.table_name,
                **self.auth_env_vars,
            },
            tracing=_lambda.Tracing.ACTIVE,
            retry_attempts=0,
            timeout=Duration.seconds(constants.API_HANDLER_LAMBDA_TIMEOUT),
            memory_size=constants.API_HANDLER_LAMBDA_MEMORY_SIZE,
            layers=[self.common_layer],
            role=role,
            log_group=log_group,
            logging_format=self.LAMBDA_LOGGING_FORMAT,
            system_log_level_v2=_lambda.SystemLogLevel.INFO,
            architecture=self.LAMBDA_ARCHITECTURE,
        )

        # POST /api/orders/
        api_resource.add_method(http_method='POST', integration=aws_apigateway.LambdaIntegration(handler=lambda_function))
        return lambda_function

    def _build_get_lambda_role(self, db: dynamodb.TableV2) -> iam.Role:
        return iam.Role(
            self,
            'GetOrderServiceRoleArn',
            assumed_by=iam.ServicePrincipal('lambda.amazonaws.com'),
            inline_policies={
                'dynamodb_db': iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=['dynamodb:GetItem'],
                            resources=[db.table_arn],
                            effect=iam.Effect.ALLOW,
                        )
                    ]
                ),
            },
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(managed_policy_name=(f'service-role/{constants.LAMBDA_BASIC_EXECUTION_ROLE}'))
            ],
        )

    def _build_delete_lambda_role(self, db: dynamodb.TableV2) -> iam.Role:
        return iam.Role(
            self,
            'DeleteOrderServiceRoleArn',
            assumed_by=iam.ServicePrincipal('lambda.amazonaws.com'),
            inline_policies={
                'dynamodb_db': iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=['dynamodb:GetItem', 'dynamodb:DeleteItem'],
                            resources=[db.table_arn],
                            effect=iam.Effect.ALLOW,
                        )
                    ]
                ),
            },
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(managed_policy_name=(f'service-role/{constants.LAMBDA_BASIC_EXECUTION_ROLE}'))
            ],
        )

    def _add_get_lambda_integration(
        self,
        api_resource: aws_apigateway.Resource,
        role: iam.Role,
        db: dynamodb.TableV2,
    ) -> _lambda.Function:
        log_group = logs.LogGroup(
            self,
            f'{constants.GET_LAMBDA}LogGroup',
            retention=logs.RetentionDays.ONE_DAY,
            removal_policy=RemovalPolicy.DESTROY,
        )

        lambda_function = _lambda.Function(
            self,
            constants.GET_LAMBDA,
            runtime=self.LAMBDA_RUNTIME,
            code=_lambda.Code.from_asset(constants.BUILD_FOLDER),
            handler='service.handlers.handle_get_order.lambda_handler',
            environment={
                constants.POWERTOOLS_SERVICE_NAME: constants.SERVICE_NAME,
                constants.POWER_TOOLS_LOG_LEVEL: 'INFO',
                'TABLE_NAME': db.table_name,
                **self.auth_env_vars,
            },
            tracing=_lambda.Tracing.ACTIVE,
            retry_attempts=0,
            timeout=Duration.seconds(constants.API_HANDLER_LAMBDA_TIMEOUT),
            memory_size=constants.API_HANDLER_LAMBDA_MEMORY_SIZE,
            layers=[self.common_layer],
            role=role,
            log_group=log_group,
            logging_format=self.LAMBDA_LOGGING_FORMAT,
            system_log_level_v2=_lambda.SystemLogLevel.INFO,
            architecture=self.LAMBDA_ARCHITECTURE,
        )

        # GET /api/orders/{order_id}
        api_resource.add_method(http_method='GET', integration=aws_apigateway.LambdaIntegration(handler=lambda_function))
        return lambda_function

    def _add_delete_lambda_integration(
        self,
        api_resource: aws_apigateway.Resource,
        role: iam.Role,
        db: dynamodb.TableV2,
    ) -> _lambda.Function:
        log_group = logs.LogGroup(
            self,
            f'{constants.DELETE_LAMBDA}LogGroup',
            retention=logs.RetentionDays.ONE_DAY,
            removal_policy=RemovalPolicy.DESTROY,
        )

        lambda_function = _lambda.Function(
            self,
            constants.DELETE_LAMBDA,
            runtime=self.LAMBDA_RUNTIME,
            code=_lambda.Code.from_asset(constants.BUILD_FOLDER),
            handler='service.handlers.handle_delete_order.lambda_handler',
            environment={
                constants.POWERTOOLS_SERVICE_NAME: constants.SERVICE_NAME,
                constants.POWER_TOOLS_LOG_LEVEL: 'INFO',
                'TABLE_NAME': db.table_name,
                **self.auth_env_vars,
            },
            tracing=_lambda.Tracing.ACTIVE,
            retry_attempts=0,
            timeout=Duration.seconds(constants.API_HANDLER_LAMBDA_TIMEOUT),
            memory_size=constants.API_HANDLER_LAMBDA_MEMORY_SIZE,
            layers=[self.common_layer],
            role=role,
            log_group=log_group,
            logging_format=self.LAMBDA_LOGGING_FORMAT,
            system_log_level_v2=_lambda.SystemLogLevel.INFO,
            architecture=self.LAMBDA_ARCHITECTURE,
        )

        # DELETE /api/orders/{order_id}
        api_resource.add_method(http_method='DELETE', integration=aws_apigateway.LambdaIntegration(handler=lambda_function))
        return lambda_function

    def _build_list_lambda_role(self, db: dynamodb.TableV2) -> iam.Role:
        return iam.Role(
            self,
            'ListOrderServiceRoleArn',
            assumed_by=iam.ServicePrincipal('lambda.amazonaws.com'),
            inline_policies={
                'dynamodb_db': iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=['dynamodb:Query'],
                            resources=[db.table_arn],
                            effect=iam.Effect.ALLOW,
                        )
                    ]
                ),
            },
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(f'service-role/{constants.LAMBDA_BASIC_EXECUTION_ROLE}'),
            ],
        )

    def _add_list_lambda_integration(
        self,
        api_resource: aws_apigateway.Resource,
        role: iam.Role,
        db: dynamodb.TableV2,
        managed_instance: LambdaManagedInstanceConstruct,
    ) -> _lambda.Function:
        log_group = logs.LogGroup(
            self,
            f'{constants.LIST_LAMBDA}LogGroup',
            retention=logs.RetentionDays.ONE_DAY,
            removal_policy=RemovalPolicy.DESTROY,
        )

        lambda_function = _lambda.Function(
            self,
            constants.LIST_LAMBDA,
            runtime=self.LAMBDA_RUNTIME,
            code=_lambda.Code.from_asset(constants.BUILD_FOLDER),
            handler='service.handlers.handle_list_orders.lambda_handler',
            environment={
                constants.POWERTOOLS_SERVICE_NAME: constants.SERVICE_NAME,
                constants.POWER_TOOLS_LOG_LEVEL: 'INFO',
                'TABLE_NAME': db.table_name,
                **self.auth_env_vars,
                'COGNITO_JWKS': self.user_pool_jwks,
            },
            tracing=_lambda.Tracing.ACTIVE,
            # no retry_attempts here: it creates an EventInvokeConfig on $LATEST, which Lambda rejects for a function
            # on a capacity provider once it has a published version. It is set on the alias below instead.
            timeout=Duration.seconds(constants.API_HANDLER_LAMBDA_TIMEOUT),
            memory_size=constants.MANAGED_INSTANCE_MEMORY_SIZE,
            ephemeral_storage_size=Size.mebibytes(constants.MANAGED_INSTANCE_EPHEMERAL_STORAGE),
            layers=[self.common_layer],
            role=role,
            log_group=log_group,
            logging_format=self.LAMBDA_LOGGING_FORMAT,
            system_log_level_v2=_lambda.SystemLogLevel.INFO,
            architecture=managed_instance.architecture,
        )

        cfn_function = cast(_lambda.CfnFunction, lambda_function.node.default_child)
        cfn_function.add_property_override(
            'CapacityProviderConfig',
            {
                'LambdaManagedInstancesCapacityProviderConfig': {
                    'CapacityProviderArn': managed_instance.capacity_provider_arn,
                    'ExecutionEnvironmentMemoryGiBPerVCpu': constants.MANAGED_INSTANCE_MEMORY_GIB_PER_VCPU,
                    'PerExecutionEnvironmentMaxConcurrency': constants.MANAGED_INSTANCE_MAX_CONCURRENCY_PER_ENV,
                },
            },
        )
        cfn_function.add_property_override(
            'FunctionScalingConfig',
            {
                'MinExecutionEnvironments': constants.MANAGED_INSTANCE_MIN_EXECUTION_ENVIRONMENTS,
                'MaxExecutionEnvironments': constants.MANAGED_INSTANCE_MAX_EXECUTION_ENVIRONMENTS,
            },
        )
        cfn_function.add_resource_dependency(managed_instance.capacity_provider)

        # Managed Instances serves only published versions — route API Gateway through an alias
        alias = _lambda.Alias(
            self,
            f'{constants.LIST_LAMBDA}LiveAlias',
            alias_name='live',
            version=lambda_function.current_version,
            retry_attempts=0,  # the EventInvokeConfig targets the alias, not $LATEST
        )

        # GET /api/orders
        api_resource.add_method(http_method='GET', integration=aws_apigateway.LambdaIntegration(handler=alias))
        return lambda_function
