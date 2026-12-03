# Synthetic WPF target for the TASK-036 Windows UI Automation practice.
param([Parameter(Mandatory)][string]$PracticeId, [switch]$Ambiguous, [switch]$NoReceipt)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
[xml]$markup = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml" Title="OmniAble native order practice"
        Width="450" Height="340" AutomationProperties.AutomationId="omni-native-order-v1">
  <StackPanel Margin="18">
    <TextBlock Text="Synthetic order form (no external submission)" FontSize="16"/>
    <Label Content="_Product" Target="{Binding ElementName=Product}"/>
    <TextBox x:Name="Product" MaxLength="100" AutomationProperties.AutomationId="product" AutomationProperties.Name="Product"/>
    <Label Content="_Quantity" Target="{Binding ElementName=Quantity}"/>
    <TextBox x:Name="Quantity" MaxLength="4" AutomationProperties.AutomationId="quantity" AutomationProperties.Name="Quantity"/>
    <Label Content="Password (excluded from recording)"/>
    <PasswordBox AutomationProperties.AutomationId="password" AutomationProperties.Name="Excluded password"/>
    <Button x:Name="Submit" Margin="0,12,0,8" Content="_Submit synthetic order" AutomationProperties.AutomationId="submit"/>
    <TextBlock x:Name="Receipt" AutomationProperties.AutomationId="receipt" Text="Waiting"/>
  </StackPanel>
</Window>
'@
$window = [Windows.Markup.XamlReader]::Load([System.Xml.XmlNodeReader]::new($markup))
$window.Title = "OmniAble native order practice $PracticeId"
$product = $window.FindName('Product')
$quantity = $window.FindName('Quantity')
$receipt = $window.FindName('Receipt')
if ($Ambiguous) {
    $duplicate = [Windows.Controls.TextBox]::new()
    [Windows.Automation.AutomationProperties]::SetAutomationId($duplicate, 'product')
    [void]$window.Content.Children.Add($duplicate)
}
$window.FindName('Submit').Add_Click({
    if (!$product.Text.Trim() -or $quantity.Text -notmatch '^[1-9][0-9]{0,3}$') {
        $receipt.Text = 'Invalid synthetic order'
    } elseif (!$NoReceipt) {
        # New receipt is scoped to the values actually accepted by this form.
        $receipt.Text = 'OK|' + [guid]::NewGuid().ToString('N') + '|' + $product.Text + '|' + $quantity.Text
    }
})
$window.Add_ContentRendered({ [void]$product.Focus() })
[void]$window.ShowDialog()
