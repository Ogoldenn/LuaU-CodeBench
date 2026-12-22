-- Public tests for T02. Standalone Luau CLI compatible; also works in Roblox Studio.
local InventoryService
if type(game) == "userdata" then
    local ReplicatedStorage = game:GetService("ReplicatedStorage")
    InventoryService = require(ReplicatedStorage.CodeBench.InventoryService)
else
    InventoryService = require("../project/src/ReplicatedStorage/CodeBench/InventoryService")
end

local passed = 0
local failed = 0

local function test(name: string, fn: () -> ())
    local ok, err = pcall(fn)
    if ok then
        passed += 1
        print("[PASS] " .. name)
    else
        failed += 1
        print("[FAIL] " .. name .. ": " .. tostring(err))
    end
end

test("P1 public regression", function()
    local definitions = {
        Potion = { maxStack = 10 },
        Sword = { maxStack = 1 },
    }

    local inv = InventoryService.new(definitions, 3)
    assert(inv:GetMaxSlots() == 3)
    assert(inv:GetUsedSlots() == 0)
    assert(inv:AddItem("Potion", 7))
    assert(inv:GetItemCount("Potion") == 7)
    assert(inv:GetUsedSlots() == 1)
    assert(inv:AddItem("Potion", 5))
    assert(inv:GetItemCount("Potion") == 12)
    assert(inv:GetUsedSlots() == 2)
    assert(inv:HasItem("Potion"))
    assert(inv:HasItem("Potion", 12))
    assert(not inv:HasItem("Potion", 13))
    assert(inv:RemoveItem("Potion", 2))
    assert(inv:GetItemCount("Potion") == 10)
    assert(inv:RemoveItem("Potion", 10))
    assert(inv:GetItemCount("Potion") == 0)
    assert(inv:GetUsedSlots() == 0)
    assert(not inv:AddItem("Unknown", 1))
    assert(not inv:AddItem("Sword", 0))
end)

print(string.format("PUBLIC_RESULT %d %d", passed, failed))
if failed > 0 then
    error(string.format("T02 public tests failed: %d", failed), 0)
end
print("T02 public tests passed")
