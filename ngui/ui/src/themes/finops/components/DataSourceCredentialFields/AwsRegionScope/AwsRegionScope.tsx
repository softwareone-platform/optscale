import Box from "@mui/material/Box";
import BaseAwsRegionScope from "@main/components/DataSourceCredentialFields/AwsRegionScope/AwsRegionScope";
import { useIsFeatureEnabled } from "@theme/hooks/useIsFeatureEnabled";

const AwsRegionScope = () => {
  const isAwsRegionScopeEnabled = useIsFeatureEnabled("aws_region_scope_enabled");

  if (!isAwsRegionScopeEnabled) {
    return <></>;
  }

  return (
    <Box
      sx={{
        borderTop: 1,
        borderBottom: 1,
        marginTop: 3,
        marginBottom: 2,
        paddingBottom: 1,
        borderColor: "divider"
      }}
    >
      <BaseAwsRegionScope />
    </Box>
  );
};

export default AwsRegionScope;
